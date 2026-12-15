--
-- PostgreSQL database dump
--

\restrict 8hYGnSnzfX5L4tdFuN8Aaby8t6h9JpMPHsyE5N8FLOXQJxW3TzhIRvNTOSoUDfA

-- Dumped from database version 18.6 (Debian 18.6-1.pgdg12+2)
-- Dumped by pg_dump version 18.6 (Debian 18.6-1.pgdg12+2)

SET statement_timeout = 0;
SET lock_timeout = 0;
SET idle_in_transaction_session_timeout = 0;
SET transaction_timeout = 0;
SET client_encoding = 'UTF8';
SET standard_conforming_strings = on;
SELECT pg_catalog.set_config('search_path', '', false);
SET check_function_bodies = false;
SET xmloption = content;
SET client_min_messages = warning;
SET row_security = off;

--
-- Name: temporal_exploration_edge; Type: VIEW; Schema: service_api_v1; Owner: -
--

CREATE VIEW service_api_v1.temporal_exploration_edge WITH (security_barrier='true') AS
 SELECT t.edge_key,
    t.source_key,
    t.target_key,
    t.relation_type,
    t.era_kind,
    t.era_label,
    'PRIMARY'::text AS era_tier
   FROM service_api_v1.temporal_candidate_edge t
UNION ALL
 SELECT f.edge_key,
    f.source_key,
    f.target_key,
    'ERA_CONTEXT_ASSOCIATION'::text AS relation_type,
    n.node_subtype AS era_kind,
    n.display_label AS era_label,
    'SECONDARY'::text AS era_tier
   FROM ((service_api_v1.filter_edge f
     JOIN graph_store_v1.edge e USING (edge_key))
     JOIN graph_store_v1.node n ON ((n.node_key = e.target_key)))
  WHERE ((f.edge_group = 'CONTENT_ERA'::text) AND (n.node_type = 'ERA'::text) AND ((e.properties ->> 'tier'::text) = 'SECONDARY'::text) AND ((e.properties ->> 'era_association_filter_eligible'::text) = 'true'::text) AND ((e.properties ->> 'graph_export_eligible'::text) = 'true'::text) AND ((e.properties ->> 'rag_text_eligible'::text) = 'true'::text) AND ((e.properties ->> 'bibliographic_noise_only'::text) = 'false'::text));


--
-- Name: TABLE temporal_exploration_edge; Type: ACL; Schema: service_api_v1; Owner: -
--

GRANT SELECT ON TABLE service_api_v1.temporal_exploration_edge TO service_read;


--
-- PostgreSQL database dump complete
--

\unrestrict 8hYGnSnzfX5L4tdFuN8Aaby8t6h9JpMPHsyE5N8FLOXQJxW3TzhIRvNTOSoUDfA
