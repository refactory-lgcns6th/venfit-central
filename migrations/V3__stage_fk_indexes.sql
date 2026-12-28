-- 승인 목록을 교체할 때 부모 행마다 자식 표 전체를 탐색하지 않도록 한다.
-- 기존 UNIQUE와 복합 인덱스의 선두 열로 검사할 수 있는 외래 키는 별도로 만들지 않는다.
CREATE INDEX listing_item_product_idx ON c02_stage.listing_item (product_id);

CREATE INDEX evidence_source_idx ON c02_stage.evidence (source_id);
CREATE INDEX evidence_listing_item_idx ON c02_stage.evidence (listing_item_id);

CREATE INDEX product_spec_listing_item_idx ON c02_stage.product_spec (listing_item_id);
CREATE INDEX product_spec_graph_schema_version_idx ON c02_stage.product_spec (graph_schema_version_id);
CREATE INDEX product_spec_evidence_listing_item_idx ON c02_stage.product_spec (evidence_id, listing_item_id);

CREATE INDEX vendor_evidence_idx ON c02_stage.vendor (evidence_id);

CREATE INDEX business_registration_vendor_idx ON c02_stage.business_registration (vendor_id);
CREATE INDEX business_registration_evidence_idx ON c02_stage.business_registration (evidence_id);

CREATE INDEX business_status_evidence_idx ON c02_stage.business_status (evidence_id);
CREATE INDEX business_status_registration_no_idx ON c02_stage.business_status (registration_no);

CREATE INDEX source_vendor_vendor_idx ON c02_stage.source_vendor (vendor_id);

CREATE INDEX site_evidence_idx ON c02_stage.site (evidence_id);

CREATE INDEX supply_relation_source_listing_idx ON c02_stage.supply_relation (source_id, listing_id);
CREATE INDEX supply_relation_listing_listing_item_idx ON c02_stage.supply_relation (listing_id, listing_item_id);
CREATE INDEX supply_relation_source_source_vendor_idx ON c02_stage.supply_relation (source_id, source_vendor_id);
CREATE INDEX supply_relation_source_vendor_vendor_idx ON c02_stage.supply_relation (source_vendor_id, vendor_id);
CREATE INDEX supply_relation_vendor_site_idx ON c02_stage.supply_relation (vendor_id, site_id);
CREATE INDEX supply_relation_evidence_listing_item_idx ON c02_stage.supply_relation (evidence_id, listing_item_id);

CREATE INDEX site_capability_evidence_idx ON c02_stage.site_capability (evidence_id);
CREATE INDEX site_capability_site_idx ON c02_stage.site_capability (site_id);

CREATE INDEX certification_listing_item_idx ON c02_stage.certification (listing_item_id);
CREATE INDEX certification_product_idx ON c02_stage.certification (product_id);
CREATE INDEX certification_vendor_site_idx ON c02_stage.certification (vendor_id, site_id);
CREATE INDEX certification_evidence_listing_item_idx ON c02_stage.certification (evidence_id, listing_item_id);

CREATE INDEX financial_record_vendor_idx ON c02_stage.financial_record (vendor_id);
CREATE INDEX financial_record_evidence_idx ON c02_stage.financial_record (evidence_id);
