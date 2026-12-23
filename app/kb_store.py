"""Postgres + pgvector repository for the unified KB, triage runs, and KB gaps."""

from __future__ import annotations

from typing import Any

from app.schemas import GapResult, KBHit, TriageResult


def _vector_literal(embedding: list[float]) -> str:
    return "[" + ",".join(f"{float(x):.6f}" for x in embedding) + "]"


class KBStore:
    """Thin data-access layer around Postgres + pgvector tables defined in sql/init.sql."""

    def __init__(self, database_url: str) -> None:
        self.database_url = database_url

    def _connect(self):
        import psycopg

        return psycopg.connect(self.database_url, autocommit=True)

    def hybrid_search(
        self,
        query_text: str,
        query_embedding: list[float],
        *,
        limit: int = 8,
        module_key: str | None = None,
        team_id: int | None = None,
        statuses: tuple[str, ...] = ("approved", "draft"),
    ) -> list[KBHit]:
        """Hybrid search combining pgvector cosine similarity and Postgres FTS via RRF.

        Approved articles receive a small boost over draft cards extracted from history.
        """
        vec = _vector_literal(query_embedding)
        sql = """
        WITH vec_hits AS (
            SELECT
                id,
                ROW_NUMBER() OVER (ORDER BY embedding <=> %(vec)s::vector) AS r_vec
            FROM kb_articles
            WHERE status = ANY(%(statuses)s)
              AND embedding IS NOT NULL
              AND (%(module_key)s::text IS NULL OR module_key = %(module_key)s)
              AND (%(team_id)s::int IS NULL OR team_id = %(team_id)s)
            ORDER BY embedding <=> %(vec)s::vector
            LIMIT 40
        ),
        fts_hits AS (
            SELECT
                id,
                ROW_NUMBER() OVER (
                    ORDER BY ts_rank_cd(search_tsv, plainto_tsquery('simple', %(q)s)) DESC
                ) AS r_fts
            FROM kb_articles
            WHERE status = ANY(%(statuses)s)
              AND search_tsv @@ plainto_tsquery('simple', %(q)s)
              AND (%(module_key)s::text IS NULL OR module_key = %(module_key)s)
              AND (%(team_id)s::int IS NULL OR team_id = %(team_id)s)
            LIMIT 40
        ),
        fused AS (
            SELECT
                COALESCE(v.id, f.id) AS id,
                COALESCE(1.0 / (60.0 + v.r_vec), 0.0)
                  + COALESCE(1.0 / (60.0 + f.r_fts), 0.0) AS rrf_score
            FROM vec_hits v
            FULL OUTER JOIN fts_hits f ON v.id = f.id
        )
        SELECT
            a.id,
            a.title,
            a.problem_summary,
            a.resolution_steps,
            a.root_cause,
            a.team_id,
            a.team_name,
            a.module_key,
            a.resolved_by_user_id,
            a.resolved_by_name,
            a.status,
            a.frequency,
            a.source_ticket_ids,
            fused.rrf_score * CASE WHEN a.status = 'approved' THEN 1.25 ELSE 1.0 END AS score
        FROM fused
        JOIN kb_articles a ON a.id = fused.id
        ORDER BY score DESC
        LIMIT %(limit)s
        """
        params = {
            "vec": vec,
            "q": query_text,
            "statuses": list(statuses),
            "module_key": module_key,
            "team_id": team_id,
            "limit": limit,
        }
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()

        return [
            KBHit(
                id=int(r[0]),
                title=str(r[1]),
                problem_summary=str(r[2]),
                resolution_steps=str(r[3]),
                root_cause=str(r[4] or ""),
                team_id=r[5],
                team_name=r[6],
                module_key=r[7],
                resolved_by_user_id=r[8],
                resolved_by_name=r[9],
                status=str(r[10]),
                frequency=int(r[11] or 1),
                source_ticket_ids=list(r[12] or []),
                score=float(r[13]),
            )
            for r in rows
        ]

    def find_near_duplicate(
        self,
        embedding: list[float],
        *,
        module_key: str | None = None,
        min_cosine_similarity: float = 0.92,
    ) -> int | None:
        """Find an existing KB card whose embedding is very close for simple deduplication."""
        vec = _vector_literal(embedding)
        sql = """
        SELECT id, 1.0 - (embedding <=> %(vec)s::vector) AS similarity
        FROM kb_articles
        WHERE embedding IS NOT NULL
          AND status IN ('draft', 'approved')
          AND (%(module_key)s::text IS NULL OR module_key = %(module_key)s)
        ORDER BY embedding <=> %(vec)s::vector
        LIMIT 1
        """
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(sql, {"vec": vec, "module_key": module_key})
            row = cur.fetchone()
        if row and float(row[1]) >= min_cosine_similarity:
            return int(row[0])
        return None

    def merge_ticket_into_article(self, article_id: int, ticket_id: int) -> None:
        sql = """
        UPDATE kb_articles
        SET
            frequency = frequency + 1,
            source_ticket_ids = (
                SELECT ARRAY(SELECT DISTINCT unnest(source_ticket_ids || ARRAY[%(tid)s::int]))
            ),
            updated_at = NOW()
        WHERE id = %(aid)s
        """
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(sql, {"aid": article_id, "tid": int(ticket_id)})

    def upsert_kb_article(
        self,
        *,
        external_key: str,
        title: str,
        problem_summary: str,
        symptoms_keywords: list[str],
        root_cause: str,
        resolution_steps: str,
        team_id: int | None,
        team_name: str | None,
        module_key: str | None,
        resolved_by_user_id: int | None,
        resolved_by_name: str | None,
        source_ticket_ids: list[int],
        status: str,
        search_text: str,
        embedding: list[float],
        resolved_at: str | None = None,
    ) -> int:
        vec = _vector_literal(embedding)
        sql = """
        INSERT INTO kb_articles (
            external_key, title, problem_summary, symptoms_keywords, root_cause,
            resolution_steps, team_id, team_name, module_key, resolved_by_user_id,
            resolved_by_name, source_ticket_ids, status, search_text, embedding,
            resolved_at, updated_at
        )
        VALUES (
            %(external_key)s, %(title)s, %(problem_summary)s, %(symptoms_keywords)s, %(root_cause)s,
            %(resolution_steps)s, %(team_id)s, %(team_name)s, %(module_key)s, %(resolved_by_user_id)s,
            %(resolved_by_name)s, %(source_ticket_ids)s, %(status)s, %(search_text)s, %(vec)s::vector,
            %(resolved_at)s::timestamptz, NOW()
        )
        ON CONFLICT (external_key) DO UPDATE SET
            title = EXCLUDED.title,
            problem_summary = EXCLUDED.problem_summary,
            symptoms_keywords = EXCLUDED.symptoms_keywords,
            root_cause = EXCLUDED.root_cause,
            resolution_steps = EXCLUDED.resolution_steps,
            team_id = EXCLUDED.team_id,
            team_name = EXCLUDED.team_name,
            module_key = EXCLUDED.module_key,
            resolved_by_user_id = EXCLUDED.resolved_by_user_id,
            resolved_by_name = EXCLUDED.resolved_by_name,
            search_text = EXCLUDED.search_text,
            embedding = EXCLUDED.embedding,
            updated_at = NOW()
        RETURNING id
        """
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(
                sql,
                {
                    "external_key": external_key,
                    "title": title,
                    "problem_summary": problem_summary,
                    "symptoms_keywords": symptoms_keywords,
                    "root_cause": root_cause,
                    "resolution_steps": resolution_steps,
                    "team_id": team_id,
                    "team_name": team_name,
                    "module_key": module_key,
                    "resolved_by_user_id": resolved_by_user_id,
                    "resolved_by_name": resolved_by_name,
                    "source_ticket_ids": source_ticket_ids,
                    "status": status,
                    "search_text": search_text,
                    "vec": vec,
                    "resolved_at": resolved_at,
                },
            )
            return int(cur.fetchone()[0])

    def has_triage_run(self, odoo_ticket_id: int) -> bool:
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM triage_runs WHERE odoo_ticket_id = %s LIMIT 1",
                (int(odoo_ticket_id),),
            )
            return cur.fetchone() is not None

    def get_triage_run(self, odoo_ticket_id: int) -> dict[str, Any] | None:
        sql = """
        SELECT
            odoo_ticket_id, ticket_name, detected_module, routing_method,
            predicted_team_id, predicted_user_id, confidence, routing_reason,
            cited_kb_ids, log_note_html, posted_message_id, applied_team, applied_user, dry_run
        FROM triage_runs
        WHERE odoo_ticket_id = %s
        """
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(sql, (int(odoo_ticket_id),))
            row = cur.fetchone()
        if not row:
            return None
        return {
            "odoo_ticket_id": int(row[0]),
            "ticket_name": row[1],
            "detected_module": row[2],
            "routing_method": row[3],
            "predicted_team_id": row[4],
            "predicted_user_id": row[5],
            "confidence": float(row[6]),
            "routing_reason": row[7],
            "cited_kb_ids": list(row[8] or []),
            "log_note_html": row[9],
            "posted_message_id": row[10],
            "applied_team": bool(row[11]),
            "applied_user": bool(row[12]),
            "dry_run": bool(row[13]),
        }

    def save_triage_run(self, result: TriageResult) -> None:
        sql = """
        INSERT INTO triage_runs (
            odoo_ticket_id, ticket_name, detected_module, routing_method,
            predicted_team_id, predicted_user_id, confidence, routing_reason,
            cited_kb_ids, log_note_html, posted_message_id, applied_team, applied_user, dry_run
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (odoo_ticket_id) DO UPDATE SET
            detected_module = EXCLUDED.detected_module,
            routing_method = EXCLUDED.routing_method,
            predicted_team_id = EXCLUDED.predicted_team_id,
            predicted_user_id = EXCLUDED.predicted_user_id,
            confidence = EXCLUDED.confidence,
            routing_reason = EXCLUDED.routing_reason,
            cited_kb_ids = EXCLUDED.cited_kb_ids,
            log_note_html = EXCLUDED.log_note_html,
            posted_message_id = EXCLUDED.posted_message_id,
            applied_team = EXCLUDED.applied_team,
            applied_user = EXCLUDED.applied_user,
            dry_run = EXCLUDED.dry_run
        """
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(
                sql,
                (
                    int(result.ticket_id),
                    result.ticket_name,
                    result.decision.detected_module,
                    result.decision.routing_method,
                    result.decision.team_id,
                    result.decision.user_id,
                    result.decision.confidence,
                    result.decision.reason,
                    result.cited_kb_ids,
                    result.log_note_html,
                    result.posted_message_id,
                    result.applied_team,
                    result.applied_user,
                    result.dry_run,
                ),
            )

    def save_kb_gap(self, gap: GapResult, *, gchat_message_name: str | None = None) -> int:
        sql = """
        INSERT INTO kb_gaps (
            odoo_ticket_id, gap_type, ai_note_summary, human_reply_summary,
            predicted_team_id, predicted_user_id, actual_team_id, actual_user_id,
            suggested_title, suggested_resolution, suggested_module, target_kb_id,
            status, gchat_message_name
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'pending', %s)
        ON CONFLICT (odoo_ticket_id) DO UPDATE SET
            gap_type = EXCLUDED.gap_type,
            ai_note_summary = EXCLUDED.ai_note_summary,
            human_reply_summary = EXCLUDED.human_reply_summary,
            actual_team_id = EXCLUDED.actual_team_id,
            actual_user_id = EXCLUDED.actual_user_id,
            suggested_title = EXCLUDED.suggested_title,
            suggested_resolution = EXCLUDED.suggested_resolution,
            suggested_module = EXCLUDED.suggested_module,
            target_kb_id = EXCLUDED.target_kb_id,
            gchat_message_name = COALESCE(EXCLUDED.gchat_message_name, kb_gaps.gchat_message_name)
        RETURNING id
        """
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(
                sql,
                (
                    int(gap.ticket_id),
                    gap.gap_type,
                    gap.ai_note_summary,
                    gap.human_reply_summary,
                    gap.predicted_team_id,
                    gap.predicted_user_id,
                    gap.actual_team_id,
                    gap.actual_user_id,
                    gap.suggested_title,
                    gap.suggested_resolution,
                    gap.suggested_module,
                    gap.target_kb_id,
                    gchat_message_name,
                ),
            )
            return int(cur.fetchone()[0])

    def set_gap_status(self, gap_id: int, status: str, reviewer: str) -> dict[str, Any] | None:
        if status not in {"approved", "dismissed"}:
            raise ValueError(f"Unsupported gap status: {status}")
        sql = """
        UPDATE kb_gaps
        SET status = %s, reviewed_by = %s, reviewed_at = NOW()
        WHERE id = %s
        RETURNING id, odoo_ticket_id, gap_type, suggested_title, suggested_resolution, suggested_module, target_kb_id, actual_team_id, actual_user_id
        """
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(sql, (status, reviewer, int(gap_id)))
            row = cur.fetchone()
        if not row:
            return None
        return {
            "id": int(row[0]),
            "odoo_ticket_id": int(row[1]),
            "gap_type": row[2],
            "suggested_title": row[3],
            "suggested_resolution": row[4],
            "suggested_module": row[5],
            "target_kb_id": row[6],
            "actual_team_id": row[7],
            "actual_user_id": row[8],
        }

    def list_pending_gaps(self, limit: int = 10) -> list[dict[str, Any]]:
        sql = """
        SELECT id, odoo_ticket_id, gap_type, suggested_title, suggested_module, created_at
        FROM kb_gaps
        WHERE status = 'pending' AND gap_type <> 'NO_GAP'
        ORDER BY created_at DESC
        LIMIT %s
        """
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(sql, (limit,))
            rows = cur.fetchall()
        return [
            {
                "id": int(r[0]),
                "odoo_ticket_id": int(r[1]),
                "gap_type": r[2],
                "suggested_title": r[3] or "",
                "suggested_module": r[4] or "",
                "created_at": str(r[5]),
            }
            for r in rows
        ]

    def has_kb_gap(self, odoo_ticket_id: int) -> bool:
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM kb_gaps WHERE odoo_ticket_id = %s LIMIT 1",
                (int(odoo_ticket_id),),
            )
            return cur.fetchone() is not None

    def update_checkpoint(
        self,
        source_name: str,
        last_ticket_id: int,
        total_ingested: int,
        *,
        last_write_date: str | None = None,
    ) -> None:
        sql = """
        INSERT INTO ingestion_checkpoints (source_name, last_ticket_id, last_write_date, total_ingested, updated_at)
        VALUES (%s, %s, %s, %s, NOW())
        ON CONFLICT (source_name) DO UPDATE SET
            last_ticket_id = EXCLUDED.last_ticket_id,
            last_write_date = COALESCE(EXCLUDED.last_write_date, ingestion_checkpoints.last_write_date),
            total_ingested = EXCLUDED.total_ingested,
            updated_at = NOW()
        """
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(sql, (source_name, int(last_ticket_id), last_write_date, int(total_ingested)))

    def get_checkpoint(self, source_name: str) -> int:
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT last_ticket_id FROM ingestion_checkpoints WHERE source_name = %s",
                (source_name,),
            )
            row = cur.fetchone()
        return int(row[0]) if row else 0

    def get_checkpoint_state(self, source_name: str) -> dict[str, Any] | None:
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT last_ticket_id, last_write_date, total_ingested FROM ingestion_checkpoints WHERE source_name = %s",
                (source_name,),
            )
            row = cur.fetchone()
        if not row:
            return None
        return {
            "last_ticket_id": int(row[0] or 0),
            "last_write_date": row[1],
            "total_ingested": int(row[2] or 0),
        }

    def get_kb_summary(self) -> dict[str, Any]:
        """Return high-level counts of ingested KB articles by status and team."""
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT COUNT(*), COALESCE(SUM(frequency), 0) FROM kb_articles")
            total_articles, total_merged = cur.fetchone()
            cur.execute(
                "SELECT status, COUNT(*) FROM kb_articles GROUP BY status ORDER BY status"
            )
            by_status = {str(r[0]): int(r[1]) for r in cur.fetchall()}
            cur.execute(
                """
                SELECT team_id, COALESCE(team_name, '(none)'), COUNT(*)
                FROM kb_articles
                GROUP BY team_id, team_name
                ORDER BY COUNT(*) DESC, team_id ASC NULLS LAST
                """
            )
            by_team = [
                {"team_id": r[0], "team_name": str(r[1]), "count": int(r[2])}
                for r in cur.fetchall()
            ]
        return {
            "total_articles": int(total_articles or 0),
            "total_tickets_represented": int(total_merged or 0),
            "by_status": by_status,
            "by_team": by_team,
        }

    def list_kb_articles(
        self,
        *,
        limit: int = 20,
        offset: int = 0,
        team_id: int | None = None,
        module_key: str | None = None,
        status: str | None = None,
        search: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if team_id is not None:
            clauses.append("team_id = %(team_id)s")
            params["team_id"] = int(team_id)
        if module_key:
            clauses.append("module_key = %(module_key)s")
            params["module_key"] = module_key.strip().lower()
        if status:
            clauses.append("status = %(status)s")
            params["status"] = status.strip().lower()
        if search:
            clauses.append("(title ILIKE %(search)s OR search_text ILIKE %(search)s)")
            params["search"] = f"%{search.strip()}%"

        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"""
        SELECT
            id, external_key, title, team_id, team_name, module_key,
            resolved_by_name, source_ticket_ids, frequency, status, resolved_at, updated_at
        FROM kb_articles
        {where}
        ORDER BY updated_at DESC, id DESC
        LIMIT %(limit)s OFFSET %(offset)s
        """
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
        return [
            {
                "id": int(r[0]),
                "external_key": r[1],
                "title": str(r[2]),
                "team_id": r[3],
                "team_name": r[4],
                "module_key": r[5],
                "resolved_by_name": r[6],
                "source_ticket_ids": list(r[7] or []),
                "frequency": int(r[8] or 1),
                "status": str(r[9]),
                "resolved_at": str(r[10]) if r[10] else None,
                "updated_at": str(r[11]) if r[11] else None,
            }
            for r in rows
        ]

    def get_kb_article(self, article_id: int) -> dict[str, Any] | None:
        sql = """
        SELECT
            id, external_key, title, problem_summary, symptoms_keywords, root_cause,
            resolution_steps, team_id, team_name, module_key, resolved_by_user_id,
            resolved_by_name, source_ticket_ids, frequency, status, resolved_at,
            created_at, updated_at
        FROM kb_articles
        WHERE id = %s
        """
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(sql, (int(article_id),))
            r = cur.fetchone()
        if not r:
            return None
        return {
            "id": int(r[0]),
            "external_key": r[1],
            "title": str(r[2]),
            "problem_summary": str(r[3]),
            "symptoms_keywords": list(r[4] or []),
            "root_cause": str(r[5] or ""),
            "resolution_steps": str(r[6]),
            "team_id": r[7],
            "team_name": r[8],
            "module_key": r[9],
            "resolved_by_user_id": r[10],
            "resolved_by_name": r[11],
            "source_ticket_ids": list(r[12] or []),
            "frequency": int(r[13] or 1),
            "status": str(r[14]),
            "resolved_at": str(r[15]) if r[15] else None,
            "created_at": str(r[16]) if r[16] else None,
            "updated_at": str(r[17]) if r[17] else None,
        }

    def list_triage_runs(self, *, limit: int = 20) -> list[dict[str, Any]]:
        sql = """
        SELECT
            odoo_ticket_id, ticket_name, detected_module, routing_method,
            predicted_team_id, predicted_user_id, confidence, cited_kb_ids,
            log_note_html, dry_run, created_at
        FROM triage_runs
        ORDER BY created_at DESC, id DESC
        LIMIT %s
        """
        with self._connect() as conn, conn.cursor() as cur:
            cur.execute(sql, (int(limit),))
            rows = cur.fetchall()
        return [
            {
                "odoo_ticket_id": int(r[0]),
                "ticket_name": str(r[1]),
                "detected_module": r[2],
                "routing_method": str(r[3]),
                "predicted_team_id": r[4],
                "predicted_user_id": r[5],
                "confidence": float(r[6]),
                "cited_kb_ids": list(r[7] or []),
                "log_note_html": str(r[8]),
                "dry_run": bool(r[9]),
                "created_at": str(r[10]) if r[10] else None,
            }
            for r in rows
        ]
