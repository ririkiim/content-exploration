BEGIN;
SET LOCAL statement_timeout='120s';
SET LOCAL jit=off;
SET LOCAL lock_timeout='5s';
CREATE MATERIALIZED VIEW IF NOT EXISTS service_api_v1.survey_theme_features AS
WITH seeds(k) AS (VALUES
('concept:C_0284c4e7d0697cf47d29a534579a8899'),
('concept:C_0473dc1a5dc5d3aed9fde5f9cc4ff5ae'),
('concept:C_063bc0c7db1d57e7a3a613db28610aee'),
('concept:C_077b930fcb9f7a48a2b1dd6704a0d442'),
('concept:C_083279b8b4eb6d34b5e5a987f6d6acf2'),
('concept:C_0a7e6300ae26ef269240dfa537c7b1d8'),
('concept:C_0e3b669e6a5fad55e409b551624cd2ce'),
('concept:C_0fcfcb8ab407165a105fd20d805947fa'),
('concept:C_1023fa195a8cdeebd1c08fb2ca359eb6'),
('concept:C_132d4824f8fe450a837d3f6b5ff132ea'),
('concept:C_1547c06990d51192c83b152e73c32214'),
('concept:C_18ba9033795582f18135e36a68e68c7f'),
('concept:C_281ec449856cb6ea71fc97e65432de0e'),
('concept:C_287f4b44855a42ce2bf865e4aac99506'),
('concept:C_29cb4943297a2f939817c216e247fc34'),
('concept:C_2a284ca78d3d0db7a74bac91edc5990a'),
('concept:C_2a94286e5d044a4beb198593dae5054f'),
('concept:C_2cb89d521ddf2d2d0bd4f24106231e3b'),
('concept:C_2d0f4c94c7518ae8fa355b051d22b859'),
('concept:C_2d9b769c271a2eede4afdd6ad71bbbc2'),
('concept:C_2e1c8613068484338c9482370b51d33e'),
('concept:C_2f44b4c1d73dbdefeaf97e7c08a538da'),
('concept:C_32c57b54956d84eecacb6e1c7643c55b'),
('concept:C_365a870e590aa01ef11ce441e2737d03'),
('concept:C_3708801e92c3ce889479f657adff87f3'),
('concept:C_39282a57ca3a48fb0694da543d01f162'),
('concept:C_3bb8a0ea6b91cb2a7501d2a07bffbaec'),
('concept:C_3d2e0bb052437f9eb3974893c66989bc'),
('concept:C_41f2918d1ed1e6285038c46d4b5cf781'),
('concept:C_433cd9150476187f1dcaae496f30452f'),
('concept:C_43da8c5be50b805a7a0da4dab38672c9'),
('concept:C_4783639475a5d46a21f63b0ffa0d51c7'),
('concept:C_47927cd073493c90dd7e4f47f59492c9'),
('concept:C_48228c2293d17efd9d0d14584d93e10d'),
('concept:C_4bb14dcb0159db2d286040d2998cf406'),
('concept:C_4c0cb23942b93765a999eb0d8b416725'),
('concept:C_51f83217ca30bc81fd81163bf73650a6'),
('concept:C_5204d3ce4a60973746fda772bebce9e0'),
('concept:C_5239bd4861b2fa37a2420fba8bae8d41'),
('concept:C_53b68e917528cddfca1896ef01bc1c73'),
('concept:C_5401f3bc71148f61ce7bb6df43b176a1'),
('concept:C_584e24c71ec97e6c55171b4d61b04ad6'),
('concept:C_586155c779c0f5f32d8f65f0aef93dc1'),
('concept:C_59a053da0ea258d12f5525636804c8c5'),
('concept:C_5a6205735ffc34d5ca9fe3800baaa9e3'),
('concept:C_5f0a57d81d9a10398a033d2dbaff9e74'),
('concept:C_642c7128993f869b6a2d51da70d4458f'),
('concept:C_6494be240e15306d88297417a24247b7'),
('concept:C_698fe206a239013938b4b620794cc335'),
('concept:C_6b9ada21bfdd12845b163d754f6bb654'),
('concept:C_6cf679acb2d6ce8fa89a508f8d128cb9'),
('concept:C_6d568a69d1afd75cf53c6e903e3743aa'),
('concept:C_6fb46fbf07172014037be5b60f977ac8'),
('concept:C_7484ef19199966ba22d8d47c911e2bbc'),
('concept:C_757ce381debdbe2430c1aa5298114b00'),
('concept:C_75b73560d36e8494f89af276c1702c63'),
('concept:C_77ac877332a19c559684c10411931f17'),
('concept:C_78941b119cf9460cd61460a2a1d6e72b'),
('concept:C_7bf2739e95dde38f503e136069556e0f'),
('concept:C_7c65e5e24293857a50ea750e07bad74f'),
('concept:C_7e386f8574926cd510ec6f5cfc8df77e'),
('concept:C_812103dea1873cab21b10bb18bedeb5e'),
('concept:C_87c5a1eaddc61626a28dcbd435a2ae9d'),
('concept:C_8b3326e0b21b67b51148ee34b42f5b48'),
('concept:C_8e9ac3b0f6cb81b600ed30e224d0f0b2'),
('concept:C_8edc691cc45ed30277e01ed89d921c72'),
('concept:C_927627dee78df08d82dbffdcb9b2a683'),
('concept:C_92dad02fb935c2ea75feeef8e33158a8'),
('concept:C_93ba40437fd9d9427653604bf4ba9774'),
('concept:C_95354b21a628a78e3d9483e137947579'),
('concept:C_957af7ec3d990cd865ecd95758739af7'),
('concept:C_959b274ff5444db67c22ce922ff287d6'),
('concept:C_96e4ff592e0bb9d9fd3d3202f85aadb8'),
('concept:C_983f5c00423c7385bd5afb276b0da9dd'),
('concept:C_9a15c196014903a30de568e5c7c48aba'),
('concept:C_9ae10cc5c13b8bb4b61ecfe5f2316de2'),
('concept:C_a0a514fe07408f7c6b2e88c49af01afe'),
('concept:C_a486d40dc70ade7acb23f7fe98610598'),
('concept:C_a5b555d7758d996fe54fa93781ce06e2'),
('concept:C_a7bc3b347abaf61acea0db38533abdea'),
('concept:C_a7d51de8121628b6b9b18ab5e97b9c49'),
('concept:C_a840f6e489172ce62161674ad23080b7'),
('concept:C_ab7ac563440027efff6c318024525ef2'),
('concept:C_ac154252361c0c92377def41ee0ba68e'),
('concept:C_b0d1614c4e5459a92a932ee9051d29e1'),
('concept:C_b0d46877f72009ef0d369a30c4cfcfac'),
('concept:C_b2a454e339ad87796e030197b8d3feae'),
('concept:C_b2b6f6056944076295e65c43eb394a5f'),
('concept:C_b407ee4a3abb3f4cba8247072c866918'),
('concept:C_b44c217ccfb58917ec965a9c08daea6e'),
('concept:C_b900c7842e8d8cfdb1e0350651d5aef3'),
('concept:C_ba3e2ae5def9230e64c8a306e35ab1f1'),
('concept:C_ba44ab6e657114fdf0c0ad4a75d5243b'),
('concept:C_bac405880d15351591c43f2b1d4a2652'),
('concept:C_bb6ddfbbef2e9671b09f11ea0394e08e'),
('concept:C_bdc2ae00dee198df9e0bd250450f8962'),
('concept:C_bfb0f4f37aa1d5f579a509be963582b8'),
('concept:C_c08661c7e0d9dc4856a5f547fe6cd8b2'),
('concept:C_c2bc31171cc6d07c0a7322b433a0f46f'),
('concept:C_c9e1dadad9903802b75113f392b38f3a'),
('concept:C_caabf97fa1404af4d0f720ba7cb53809'),
('concept:C_ce60145431f29917c9bc7a33b77bdf06'),
('concept:C_cfb490b78c6ae657a89202579ea3e3de'),
('concept:C_d013424a859b0945e20e1e12a331b4c2'),
('concept:C_d04d3db285bfe6461ccb80f47f41ebe3'),
('concept:C_d21d5383c628d1bcb3bc410d7375f8dd'),
('concept:C_d27c6bfd34eab88f7cfbde1fbf2ec81f'),
('concept:C_d30cd99e62c438399890eaa8281ffa7d'),
('concept:C_d361ec9cea98d3eecf03162dcbcc3b7c'),
('concept:C_d4d49e145fe1ecc1d3835d1d6fe709de'),
('concept:C_d7e4b1e48b3b3ba7a33fb21e44431a89'),
('concept:C_d92638161e03115a3748b6204a819e79'),
('concept:C_da61a6258f998f0b2f2dc80602a4094b'),
('concept:C_dbd99fa40fd9c72148dcfa0253f75137'),
('concept:C_dd39eaa18dabfc5a971269724cd960a8'),
('concept:C_ddd8d9a961b578e6cff3f160d253560c'),
('concept:C_dee4b4ba4ec3841d5aabbed1f3338dea'),
('concept:C_e16c884f5a5c64c34ca1426eb1633499'),
('concept:C_e1df6a22ee04541877aaf94fd74776f1'),
('concept:C_e2d885b69e07dde99c8e878187d1c709'),
('concept:C_e2dd5ecb651d7fbb5b98f6c500ab3cff'),
('concept:C_e2e0b96e2474444d4df1bfbd62dadaf4'),
('concept:C_e586f059d2d9c5700d1a98d10561fc5e'),
('concept:C_e5c202d065403358add6a8b0c3a475f8'),
('concept:C_e64c9daccd519fe2b9d39fb8fc884c6c'),
('concept:C_e87b1f83709465419369961af19052e4'),
('concept:C_e964ef38970fa599e835bd44daea6e6a'),
('concept:C_ebdee4030521b99c7467b52dbbe871cb'),
('concept:C_ed51ebdf8335167948c45ce24aaaae06'),
('concept:C_eff195940097c9c7cd40eecbcb3c0a63'),
('concept:C_f04bdb6c929e1f69cbdb37df6ae24727'),
('concept:C_f2c88839a1256a2a6c378b7ca483756c'),
('concept:C_f3f19c237bf97044ff3b180ab1fb9064'),
('concept:C_f7b45b268619273c43c253b7172d22cd'),
('concept:C_f808224910c1f6de7618285769a372ba'),
('concept:C_f892b621cf01e10a37e83148af4e703f'),
('concept:C_f96b49d6a4e0b6e44c55fdaf60d1cc1a'),
('concept:C_fa6bb10a9d959ec90a4b6ad36cb371a0'),
('concept:C_fbb6d345830869aa0856aeb192132b45'),
('concept:C_fc3b95a378b6bf0aecd09b25d981e38e'),
('concept:C_fcadea60c12214c38133edb6cc921875'),
('concept:C_fd52b4cdaab4f4bfa0602c2de15eb564'),
('concept:C_fdf33888df24995d316b983522cb918f')
), links AS MATERIALIZED (
 SELECT k AS seed_key,k AS neighbor_key,'keyword'::text AS preference_type,1.0::double precision AS weight,1.0::double precision AS quality FROM seeds
 UNION ALL
 SELECT s.k,e.target_key,'keyword',0.25,e.score FROM seeds s JOIN service_api_v1.semantic_edge e ON e.source_key COLLATE "C"=s.k WHERE e.edge_group='CONCEPT_RELATION' AND e.score>=0.85
 UNION ALL
 SELECT s.k,e.source_key,'keyword',0.25,e.score FROM seeds s JOIN service_api_v1.semantic_edge e ON e.target_key COLLATE "C"=s.k WHERE e.edge_group='CONCEPT_RELATION' AND e.score>=0.85
 UNION ALL
 SELECT s.k,o.topic_key,'topic',0.35,1.0 FROM seeds s JOIN service_api_v1.topic_concept_overlap o ON o.concept_key COLLATE "C"=s.k
), wanted AS MATERIALIZED (SELECT DISTINCT neighbor_key FROM links),
 labels AS MATERIALIZED (
 SELECT n.node_key,n.node_type,n.display_label
 FROM wanted w
 CROSS JOIN LATERAL (
     SELECT n.node_key,n.node_type,n.display_label
     FROM service_api_v1.node n
     WHERE n.node_key COLLATE "C" = w.neighbor_key COLLATE "C"
     OFFSET 0
 ) n
 )
SELECT l.seed_key,l.neighbor_key,l.preference_type,n.display_label,MAX(l.weight) AS weight,MAX(l.quality) AS quality
FROM links l JOIN labels n ON n.node_key=l.neighbor_key
WHERE (l.preference_type='topic' AND n.node_type='TOPIC') OR (l.preference_type='keyword' AND n.node_type='CONCEPT' AND EXISTS (SELECT 1 FROM generate_series(1, char_length(n.display_label)) AS pos(i) WHERE ascii(substr(n.display_label, pos.i, 1)) BETWEEN 44032 AND 55203))
GROUP BY 1,2,3,4 WITH NO DATA;
CREATE INDEX IF NOT EXISTS survey_theme_features_seed_idx ON service_api_v1.survey_theme_features(seed_key);
CREATE MATERIALIZED VIEW IF NOT EXISTS service_api_v1.survey_genres AS
SELECT DISTINCT c.content_type, ce.entity_name AS value
FROM service_api_v1.structured_edge_detail ce JOIN service_api_v1.content c ON c.content_id=ce.content_id
WHERE ce.link_role='genre' AND ce.entity_type='GENRE' AND c.content_type IN ('movie','tv') WITH NO DATA;
REFRESH MATERIALIZED VIEW service_api_v1.survey_theme_features;
REFRESH MATERIALIZED VIEW service_api_v1.survey_genres;
REVOKE ALL ON service_api_v1.survey_theme_features,service_api_v1.survey_genres FROM PUBLIC;
GRANT SELECT ON service_api_v1.survey_theme_features,service_api_v1.survey_genres TO service_read;
ANALYZE service_api_v1.survey_theme_features;
ANALYZE service_api_v1.survey_genres;
DO $$ BEGIN IF (SELECT count(DISTINCT seed_key) FROM service_api_v1.survey_theme_features WHERE weight=1) <> 143 THEN RAISE EXCEPTION 'Survey seed coverage mismatch'; END IF; END $$;
COMMIT;
SELECT preference_type, count(*) FROM service_api_v1.survey_theme_features GROUP BY 1;
SELECT * FROM service_api_v1.survey_genres ORDER BY 1,2;
