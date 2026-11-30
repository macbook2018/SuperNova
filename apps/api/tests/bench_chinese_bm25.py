"""Run explicitly with pytest -s against a disposable PostgreSQL database."""

from sqlalchemy import event, select, text
from test_chinese_bm25 import add_document, build, candidates, enable, make_kb
from test_knowledge_postgres import postgres_session_factory

pg_sessions = postgres_session_factory


def plan_nodes(node):
    yield node
    for child in node.get("Plans", []):
        yield from plan_nodes(child)


def test_published_product_lookup_plan(pg_sessions):
    with pg_sessions() as db:
        kb = make_kb(db, "synthetic query plan")
        product_count = 1200
        add_document(
            db,
            kb,
            "catalog",
            [
                f"产品 SN-{i:04d} 售价 {10 + i} 元，附带编号 PART-{i:04d} 的配件。"
                for i in range(product_count)
            ],
        )
        enable(db, kb)
        build(pg_sessions)
        for table in (
            "knowledge_lexical_terms",
            "knowledge_lexical_postings",
            "knowledge_lexical_parts",
            "knowledge_chunks",
            "knowledge_documents",
        ):
            db.execute(text(f"ANALYZE {table}"))

        db.execute(select(1))
        conn = db.connection()
        statements = []

        def capture(_conn, _cursor, statement, parameters, _context, _executemany):
            statements.append((statement, parameters))

        event.listen(conn, "before_cursor_execute", capture)
        try:
            rows = candidates(db, kb, "SN-0789")
        finally:
            event.remove(conn, "before_cursor_execute", capture)
        assert len(statements) == 1
        assert any(c.chunk_index == 789 and kind == "lexical" for c, _, kind, _, _ in rows)
        sql, parameters = statements[0]
        plan = conn.exec_driver_sql(
            "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, parameters
        ).scalar_one()[0]
        print(
            f"PostgreSQL {conn.dialect.server_version_info} | {product_count} active chunks | "
            f"planning {plan['Planning Time']} ms | execution {plan['Execution Time']} ms"
        )
        for node in plan_nodes(plan["Plan"]):
            name = node.get("Index Name") or node.get("Relation Name") or ""
            if "lexical" in name and node["Actual Loops"] > 0:
                print(
                    f"{node['Node Type']}: {name}, rows={node['Actual Rows']}, "
                    f"loops={node['Actual Loops']}, shared hits={node['Shared Hit Blocks']}"
                )
