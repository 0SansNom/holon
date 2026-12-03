-- Marking categories and markings are ontology definitions: they belong
-- on the same cross-replica clock as the other registries. Instance
-- markings stay off this clock; they are data, and the search queue
-- already covers them.
DROP TRIGGER IF EXISTS holon_epoch_marking_category ON marking_category;
CREATE TRIGGER holon_epoch_marking_category
    AFTER INSERT OR UPDATE OR DELETE ON marking_category
    FOR EACH ROW EXECUTE FUNCTION holon_bump_ontology_epoch();

DROP TRIGGER IF EXISTS holon_epoch_marking ON marking;
CREATE TRIGGER holon_epoch_marking
    AFTER INSERT OR UPDATE OR DELETE ON marking
    FOR EACH ROW EXECUTE FUNCTION holon_bump_ontology_epoch();
