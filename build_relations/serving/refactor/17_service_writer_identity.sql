GRANT USAGE ON SCHEMA service_api_v1 TO service_write;

GRANT SELECT (entity_id, canonical_entity_id, entity_type)
ON service_api_v1.structured_entity TO service_write;
