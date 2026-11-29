"""Erase draft text and audit copies when any worker soft-deletes the source document."""

CREATE_CLEANUP = (
    """CREATE FUNCTION sn_delete_chunk_drafts() RETURNS trigger AS $$
       BEGIN
           DELETE FROM knowledge_chunk_drafts WHERE tenant_id = NEW.tenant_id
             AND knowledge_base_id = NEW.knowledge_base_id AND document_id = NEW.id;
           RETURN NULL;
       END;
       $$ LANGUAGE plpgsql SET search_path FROM CURRENT""",
    """CREATE TRIGGER ki_draft_document_deleted AFTER UPDATE OF status ON knowledge_documents
       FOR EACH ROW WHEN (NEW.status = 'deleted' AND OLD.status IS DISTINCT FROM NEW.status)
       EXECUTE FUNCTION sn_delete_chunk_drafts()""",
)
DROP_CLEANUP = (
    "DROP TRIGGER ki_draft_document_deleted ON knowledge_documents",
    "DROP FUNCTION sn_delete_chunk_drafts()",
)
