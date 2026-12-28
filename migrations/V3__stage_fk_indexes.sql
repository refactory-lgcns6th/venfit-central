-- 승인 목록을 교체할 때 부모 행마다 자식 표 전체를 탐색하지 않도록 한다.
CREATE INDEX evidence_listing_item_idx ON c02_stage.evidence (listing_item_id);
CREATE INDEX vendor_evidence_idx ON c02_stage.vendor (evidence_id);
