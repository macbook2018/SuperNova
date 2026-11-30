"""Frozen guards for derived terms, including writes from older application images."""

CREATE_GUARDS = []
DROP_GUARDS = []
for table, version, legacy in (
    ("knowledge_chunks", "index_version", True),
    ("knowledge_index_chunks", "release_id", False),
):
    key = "v1" if legacy else "release"
    for operation, references, changed in (
        ("insert", "NEW TABLE AS new_rows", "SELECT * FROM new_rows"),
        ("delete", "OLD TABLE AS old_rows", "SELECT * FROM old_rows"),
        (
            "update",
            "OLD TABLE AS old_rows NEW TABLE AS new_rows",
            "SELECT * FROM old_rows UNION ALL SELECT * FROM new_rows",
        ),
    ):
        name = f"sn_bm_{key}_{operation}"
        condition = (
            f"p.release_id IS NULL AND p.source_version = r.{version}"
            if legacy
            else f"p.release_id = r.{version}"
        )
        # Project the scope columns before UNION; wide embedding columns need not be copied.
        fields = f"tenant_id, knowledge_base_id, document_id, {version}"
        rows = changed.replace("*", fields)
        CREATE_GUARDS.extend(
            (
                f"""CREATE FUNCTION {name}() RETURNS trigger AS $$
                BEGIN
                    IF NOT EXISTS (SELECT 1 FROM knowledge_lexical_parts) THEN RETURN NULL; END IF;
                    DELETE FROM knowledge_lexical_parts p USING (SELECT DISTINCT {fields}
                        FROM ({rows}) all_rows) r
                    WHERE p.tenant_id = r.tenant_id AND p.knowledge_base_id = r.knowledge_base_id
                      AND p.document_id = r.document_id AND {condition};
                    RETURN NULL;
                END; $$ LANGUAGE plpgsql SET search_path FROM CURRENT""",
                f"""CREATE TRIGGER {name} AFTER {operation.upper()} ON {table}
                REFERENCING {references} FOR EACH STATEMENT EXECUTE FUNCTION {name}()""",
            )
        )
        DROP_GUARDS.extend((f"DROP TRIGGER {name} ON {table}", f"DROP FUNCTION {name}()"))

CREATE_GUARDS.extend(
    (
        """CREATE FUNCTION sn_bm_soft_delete() RETURNS trigger AS $$
       BEGIN
          DELETE FROM knowledge_lexical_parts WHERE tenant_id = NEW.tenant_id
            AND knowledge_base_id = NEW.knowledge_base_id AND document_id = NEW.id;
          RETURN NULL;
       END; $$ LANGUAGE plpgsql SET search_path FROM CURRENT""",
        """CREATE TRIGGER sn_bm_soft_delete AFTER UPDATE OF status ON knowledge_documents
       FOR EACH ROW WHEN (NEW.status = 'deleted' AND OLD.status IS DISTINCT FROM NEW.status)
       EXECUTE FUNCTION sn_bm_soft_delete()""",
    )
)
DROP_GUARDS.extend(
    ("DROP TRIGGER sn_bm_soft_delete ON knowledge_documents", "DROP FUNCTION sn_bm_soft_delete()")
)
