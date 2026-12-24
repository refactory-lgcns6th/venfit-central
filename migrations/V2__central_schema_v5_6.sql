-- DB v5.6 · C-04 item_name은 원문, signal_group.item_name은 집계 표시명이다. 동의 고객사 3곳부터 자동 배포한다.
-- 벤핏 중앙 RDS 경량 v5.6 · C-04 원문 수신과 판정 분리 | PostgreSQL
-- 신규 개발 DB 전용. 기존 venfit 스키마가 있으면 중단한다. 이관·삭제 작업 없음.
-- L1/L2 관측과 복수 근거 목록은 S3에 둔다. RDS의 evidence_id는 대표 근거 한 건이다.
CREATE SCHEMA venfit;
SET LOCAL search_path = venfit, pg_catalog;

-- 1. 실행과 출처. 입출력 문서 목록은 S3 실행 명세로 관리한다.
CREATE TABLE processing_run (
    run_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    stage text NOT NULL CHECK (stage IN ('L0', 'L1', 'L2', 'L4')),
    started_at timestamptz NOT NULL,
    finished_at timestamptz,
    result_uri text,
    CHECK (finished_at >= started_at),
    manifest_uri text,
    llm_call_count integer NOT NULL DEFAULT 0 CHECK (llm_call_count >= 0),
    llm_cost_usd numeric(10,6) CHECK (llm_cost_usd >= 0 AND llm_cost_usd <> 'NaN'::numeric)
);
COMMENT ON COLUMN processing_run.llm_call_count IS '중앙 처리 실행별 실제 LLM 호출 수. 재시도 포함, 호출 전 차단 제외.';
COMMENT ON COLUMN processing_run.llm_cost_usd IS '실행별 LLM 실비 합계(USD). 일부라도 비용 미확인이면 NULL. 고객사 T-33과 분리.';

-- 배포별 포함·철회 목록은 S3 묶음에 기록한다.
CREATE TABLE data_release (
    release_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    bundle_version bigint NOT NULL UNIQUE,
    created_at timestamptz NOT NULL, -- C-01 manifest 생성 시각
    manifest_uri text NOT NULL CHECK (btrim(manifest_uri) <> ''), -- 만료 URL 제외
    release_tag text UNIQUE,
    bundle_uri text,
    released_at timestamptz NOT NULL,
    dataset_versions jsonb CHECK (jsonb_typeof(dataset_versions) = 'object'),
    has_full_bundle boolean NOT NULL
);
COMMENT ON COLUMN data_release.dataset_versions IS '배포 시점에 C-01 서명 목록에서 산출한 데이터셋별 최신 판본. 원본은 manifest_uri에서 확인한다.';
COMMENT ON COLUMN data_release.has_full_bundle IS '이번 배포 묶음에 신규 설치·복구용 전체본이 포함됐는지 기록한다.';

CREATE TABLE source (
    source_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_name text NOT NULL
);

-- 분류는 출처별 경로 배열로 보관한다. 예: [["부품","모터"],["신상품"]]
CREATE TABLE listing (
    listing_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_id bigint NOT NULL REFERENCES source,
    source_listing_key text NOT NULL,
    listing_url text,
    UNIQUE (source_id, source_listing_key),
    UNIQUE (source_id, listing_id),
    category_paths jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(category_paths) = 'array')
);

-- 2. 공통 제품 연결은 선택 사항이다. 추천 Item은 항상 listing_item_id다.
CREATE TABLE product (
    product_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY
);

-- #15,16 세부 제품명과 모델명
CREATE TABLE listing_item (
    listing_item_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    listing_id bigint NOT NULL REFERENCES listing,
    product_id bigint REFERENCES product,
    raw_item_name text,
    raw_model_name text,
    raw_configuration text,
    UNIQUE (listing_id, listing_item_id)
);

-- 원문 판본별 S3 경로와 인용 위치. 모델별 근거는 한 Item에만 귀속시킨다.
-- 공통 표를 두 Item에 적용할 경우 같은 위치를 각 Item에 한 번씩 인용한다.
CREATE TABLE evidence (
    evidence_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_id bigint NOT NULL REFERENCES source,
    source_url text,
    s3_uri text NOT NULL,
    captured_at timestamptz NOT NULL,
    locator text NOT NULL,
    excerpt text,
    listing_item_id bigint REFERENCES listing_item,
    UNIQUE (evidence_id, listing_item_id)
);

CREATE TABLE graph_schema_version (
    graph_schema_version_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    version_tag text NOT NULL UNIQUE,
    schema_data jsonb NOT NULL  -- 단위 정책 및 그래프 변환 규칙
);

-- C-01 schemas[] → T-32. 그래프 판본 하나에 종류별 공개용 스키마를 보존한다.
-- product_spec.spec_type(범주/수치)과 구별한다.
CREATE TABLE graph_spec_schema (
    graph_schema_version_id bigint NOT NULL REFERENCES graph_schema_version,
    spec_type text NOT NULL CHECK (btrim(spec_type) <> ''),
    schema_doc jsonb NOT NULL,
    PRIMARY KEY (graph_schema_version_id, spec_type),
    CHECK (jsonb_typeof(schema_doc) = 'object'
       AND schema_doc ?& ARRAY['specType','nodes','relations','properties','units']
       AND jsonb_typeof(schema_doc->'specType') = 'string'
       AND schema_doc->>'specType' = spec_type
       AND jsonb_typeof(schema_doc->'nodes') = 'array'
       AND jsonb_typeof(schema_doc->'relations') = 'array'
       AND jsonb_typeof(schema_doc->'properties') = 'array'
       AND jsonb_typeof(schema_doc->'units') = 'array')
);

-- #17,18 검증된 규격과 소재만 L4 작성자가 등록한다. 원천 관측은 S3에 유지한다.
-- 모델·조건·단위 판정은 적재 전에 수행한다. DB는 지정된 근거의 Item 일치를 강제한다.
CREATE TABLE product_spec (
    product_spec_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    listing_item_id bigint NOT NULL REFERENCES listing_item,
    graph_schema_version_id bigint NOT NULL REFERENCES graph_schema_version,
    spec_name text NOT NULL,
    raw_value text NOT NULL,
    spec_type text NOT NULL CHECK (spec_type IN ('범주','수치')),
    spec_data jsonb NOT NULL CHECK (spec_data <> 'null'::jsonb),
    run_id bigint NOT NULL REFERENCES processing_run,
    evidence_id bigint NOT NULL,
    FOREIGN KEY (evidence_id, listing_item_id) REFERENCES evidence (evidence_id, listing_item_id)
);
CREATE INDEX product_spec_item_idx ON product_spec (listing_item_id);

-- 3. 업체 원장과 출처별 판매·제조·유통 관계
-- #1,3,9 업체명, 사업자등록번호, 번호별 영업 상태 이력
CREATE TABLE vendor (
    vendor_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    vendor_name text NOT NULL,
    run_id bigint NOT NULL REFERENCES processing_run,
    evidence_id bigint NOT NULL REFERENCES evidence
);

CREATE TABLE business_registration (
    registration_no text PRIMARY KEY CONSTRAINT business_registration_no_10_digits CHECK (registration_no ~ '^[0-9]{10}$'),
    vendor_id bigint NOT NULL REFERENCES vendor,
    run_id bigint NOT NULL REFERENCES processing_run,
    evidence_id bigint NOT NULL REFERENCES evidence
);

CREATE TABLE business_status (
    business_status_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id bigint NOT NULL REFERENCES processing_run,
    evidence_id bigint NOT NULL REFERENCES evidence,
    registration_no text NOT NULL REFERENCES business_registration,
    status_name text NOT NULL,
    checked_at timestamptz NOT NULL
);

CREATE TABLE source_vendor (
    source_vendor_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_id bigint NOT NULL REFERENCES source,
    vendor_id bigint REFERENCES vendor,
    raw_vendor_name text NOT NULL,
    raw_registration_no text,
    UNIQUE (source_id, source_vendor_id),
    UNIQUE (source_vendor_id, vendor_id)
);

-- #6,8 사업장 주소와 본사 여부. 복수 사업장은 같은 vendor_id로 묶는다.
CREATE TABLE site (
    site_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    vendor_id bigint NOT NULL REFERENCES vendor,
    address text,
    is_head_office boolean,
    UNIQUE (vendor_id, site_id),
    run_id bigint NOT NULL REFERENCES processing_run,
    evidence_id bigint NOT NULL REFERENCES evidence
);

-- #20 한 품목과 한 원천 업체 사이의 역할. 미확인 업체에 임의의 사업장을 연결하지 않는다.
CREATE TABLE supply_relation (
    supply_relation_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id bigint NOT NULL REFERENCES processing_run,
    evidence_id bigint NOT NULL,
    source_id bigint NOT NULL,
    listing_id bigint NOT NULL,
    listing_item_id bigint NOT NULL,
    source_vendor_id bigint NOT NULL,
    role_code text NOT NULL,
    vendor_id bigint,
    site_id bigint,
    FOREIGN KEY (source_id, listing_id) REFERENCES listing (source_id, listing_id),
    FOREIGN KEY (listing_id, listing_item_id) REFERENCES listing_item (listing_id, listing_item_id),
    FOREIGN KEY (source_id, source_vendor_id) REFERENCES source_vendor (source_id, source_vendor_id),
    FOREIGN KEY (source_vendor_id, vendor_id) REFERENCES source_vendor (source_vendor_id, vendor_id),
    FOREIGN KEY (vendor_id, site_id) REFERENCES site (vendor_id, site_id),
    FOREIGN KEY (evidence_id, listing_item_id) REFERENCES evidence (evidence_id, listing_item_id),
    CHECK (site_id IS NULL OR vendor_id IS NOT NULL)
);

CREATE INDEX supply_relation_item_idx ON supply_relation (listing_item_id, role_code);

-- 4. #21,22,23,26,33 사업장 공정·소재·설비
CREATE TABLE site_capability (
    site_capability_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id bigint NOT NULL REFERENCES processing_run,
    evidence_id bigint NOT NULL REFERENCES evidence,
    site_id bigint NOT NULL REFERENCES site,
    process_name text,
    processable_material text,
    equipment_type text,
    equipment_spec text,
    inspection_equipment text,
    CHECK (num_nonnulls(process_name, processable_material, equipment_type,
                        equipment_spec, inspection_equipment) > 0)
);

-- #31,32 인증 한 행은 보유 업체와 확인된 범위 한 조합이다. NULL은 전 범위를 뜻하지 않는다.
-- 공통 제품 미확정 상태에서도 Item에 직접 연결한다. 여러 범위는 각각 한 행씩 기록한다.
CREATE TABLE certification (
    certification_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id bigint NOT NULL REFERENCES processing_run,
    evidence_id bigint NOT NULL REFERENCES evidence,
    vendor_id bigint NOT NULL REFERENCES vendor,
    certification_type text NOT NULL,
    certification_name text NOT NULL,
    certificate_no text,
    site_id bigint,
    listing_item_id bigint REFERENCES listing_item,
    product_id bigint REFERENCES product,
    CHECK (num_nonnulls(listing_item_id, product_id) <= 1),
    FOREIGN KEY (vendor_id, site_id) REFERENCES site (vendor_id, site_id),
    FOREIGN KEY (evidence_id, listing_item_id) REFERENCES evidence (evidence_id, listing_item_id)
);

-- #38,39,43,44,45 회계기간별 재무. 미확보 금액은 NULL.
CREATE TABLE financial_record (
    financial_record_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id bigint NOT NULL REFERENCES processing_run,
    evidence_id bigint NOT NULL REFERENCES evidence,
    vendor_id bigint NOT NULL REFERENCES vendor,
    period_start date NOT NULL,
    period_end date NOT NULL,
    amount_unit text NOT NULL,
    revenue numeric,
    operating_profit numeric,
    total_assets numeric,
    total_liabilities numeric,
    total_equity numeric,
    CHECK (period_start <= period_end)
);

-- 5. 중앙 전용 가명만 저장한다. 동의 이력은 신호와 별개로 유지한다.
CREATE TABLE customer_consent (
    consent_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    customer_ref text NOT NULL CHECK (btrim(customer_ref) <> ''),
    action text NOT NULL CHECK (action IN ('GRANT', 'REVOKE')),
    request_id uuid NOT NULL UNIQUE,
    requested_at timestamptz NOT NULL,  -- 고객사 요청 시각
    received_at timestamptz NOT NULL    -- Lambda가 최초 수신 시 기록한 서버 시각
);
CREATE INDEX customer_consent_latest_idx
    ON customer_consent (customer_ref, received_at DESC, (action='REVOKE') DESC, request_id DESC);

-- C-07. 동일 UUID 재시도는 원 요청의 응답만 반환한다.
CREATE FUNCTION record_consent(p_customer text, p_request uuid, p_action text, p_at timestamptz,
                               p_received_at timestamptz)
RETURNS text LANGUAGE plpgsql SET search_path = pg_catalog, venfit AS $$
BEGIN
    INSERT INTO venfit.customer_consent(customer_ref,request_id,action,requested_at,received_at)
    VALUES (p_customer,p_request,p_action,p_at,p_received_at) ON CONFLICT (request_id) DO NOTHING;
    IF NOT FOUND AND NOT EXISTS (
        SELECT 1 FROM venfit.customer_consent
        WHERE request_id = p_request AND customer_ref = p_customer
          AND action = p_action AND requested_at = p_at
    ) THEN
        RAISE EXCEPTION 'consent request_id conflict' USING ERRCODE = '22023';
    END IF;
    RETURN CASE p_action WHEN 'GRANT' THEN 'GRANTED' ELSE 'REVOKED' END;
END;
$$;

-- 동률이면 철회 우선. 같은 동작끼리는 요청 UUID로 순서를 고정한다.
CREATE VIEW customer_consent_current AS
SELECT DISTINCT ON (customer_ref) customer_ref,action,requested_at,request_id,received_at
FROM customer_consent
ORDER BY customer_ref,received_at DESC,(action='REVOKE') DESC,request_id DESC;

-- 축 표기는 그대로 유지한다. 판정용 단위 환산·동일성 검증은 중앙 배치에서 처리한다.
CREATE FUNCTION normalize_signal_spec(items jsonb) RETURNS jsonb
LANGUAGE plpgsql IMMUTABLE STRICT SET search_path = pg_catalog AS $$
DECLARE
    part jsonb;
    prev_axis text;
    axis_name text;
    normalized jsonb := '[]';
BEGIN
    IF jsonb_typeof(items) <> 'array' THEN RETURN NULL; END IF;
    IF jsonb_array_length(items) > 10 THEN RETURN NULL; END IF;
    FOR part IN SELECT value FROM jsonb_array_elements(items)
                ORDER BY (value->>'axis') COLLATE "C" LOOP
        IF jsonb_typeof(part) <> 'object' THEN RETURN NULL; END IF;
        IF NOT (part ?& ARRAY['axis','value'])
           OR (part - ARRAY['axis','value','unit']) <> '{}'::jsonb
           OR jsonb_typeof(part->'axis') <> 'string'
           OR jsonb_typeof(part->'value') NOT IN ('number','string','boolean')
           OR jsonb_typeof(part->'unit') NOT IN ('string','null')
           OR btrim(part->>'value') = '' THEN RETURN NULL; END IF;
        axis_name := part->>'axis';
        IF btrim(axis_name) = '' OR axis_name <> btrim(axis_name)
           OR axis_name COLLATE "C" = prev_axis THEN RETURN NULL; END IF;
        prev_axis := axis_name;
        IF part->'unit' = 'null'::jsonb THEN part := part - 'unit'; END IF;
        IF jsonb_typeof(part->'value') = 'number' THEN
            part := jsonb_set(part, '{value}', to_jsonb(trim_scale((part->>'value')::numeric)));
        END IF;
        normalized := normalized || jsonb_build_array(part);
    END LOOP;
    RETURN normalized;
END;
$$;

CREATE FUNCTION signal_spec_key(items jsonb) RETURNS text
LANGUAGE sql IMMUTABLE STRICT SET search_path = pg_catalog AS $$
    SELECT encode(sha256(convert_to(venfit.normalize_signal_spec(items)::text, 'UTF8')), 'hex')
$$;

-- 표현·정의는 중앙이 관리한다. 고객사와 그래프는 같은 UUID를 받는다.
CREATE TABLE expression (
    term_id uuid PRIMARY KEY DEFAULT gen_random_uuid()
        CHECK (substring(term_id::text,15,1)='4' AND substring(term_id::text,20,1) IN ('8','9','a','b')),
    source_id bigint NOT NULL REFERENCES source,
    expression_type text NOT NULL CHECK (expression_type IN ('category','item','spec_name','spec_value')),
    raw_text text NOT NULL CHECK (btrim(raw_text)<>''),
    context jsonb NOT NULL CHECK (jsonb_typeof(context)='object'),
    definition text CHECK (btrim(definition)<>''),
    UNIQUE(source_id,expression_type,raw_text,context)
);

CREATE FUNCTION protect_identity() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'immutable identity in %', TG_TABLE_NAME USING ERRCODE='23514';
END;
$$;
CREATE TRIGGER expression_identity BEFORE UPDATE OF term_id,source_id,expression_type,raw_text,context OR DELETE
ON expression FOR EACH ROW EXECUTE FUNCTION protect_identity();

CREATE FUNCTION register_expression(src bigint, kind text, original text, ctx jsonb)
RETURNS uuid LANGUAGE sql SET search_path=pg_catalog,venfit AS $$
    INSERT INTO expression(source_id,expression_type,raw_text,context)
    VALUES (src,kind,original,ctx)
    ON CONFLICT(source_id,expression_type,raw_text,context)
    DO UPDATE SET definition=expression.definition
    RETURNING term_id
$$;

-- 2A는 중앙 배치의 판정 절차다. 그룹은 표현 식별자와 별개다.
CREATE TABLE signal_group (
    summary_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    business_no text NOT NULL CHECK (business_no ~ '^[0-9]{10}$'),
    item_concept text NOT NULL CHECK (btrim(item_concept)<>''),
    spec jsonb NOT NULL CHECK (venfit.normalize_signal_spec(spec) IS NOT NULL AND spec=venfit.normalize_signal_spec(spec)),
    spec_key text GENERATED ALWAYS AS (venfit.signal_spec_key(spec)) STORED NOT NULL,
    item_name text NOT NULL CHECK (btrim(item_name)<>''),
    UNIQUE (business_no,item_concept,spec_key),
    UNIQUE (summary_id,business_no)
);
CREATE TRIGGER group_identity BEFORE UPDATE OF summary_id,business_no,item_concept,spec OR DELETE
ON signal_group FOR EACH ROW EXECUTE FUNCTION protect_identity();

-- 원문 보존. 같은 S3 객체를 다시 읽어도 순번별로 한 번만 저장한다.
CREATE TABLE signal_inbox (
    inbox_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    object_key text NOT NULL CHECK (btrim(object_key)<>''),
    row_no integer NOT NULL CHECK (row_no BETWEEN 1 AND 500),
    payload_hash text NOT NULL,
    customer_ref text NOT NULL CHECK (btrim(customer_ref)<>''),
    received_at timestamptz NOT NULL,
    business_no text NOT NULL CHECK (business_no ~ '^[0-9]{10}$'),
    item_name text NOT NULL CHECK (btrim(item_name)<>''),
    raw_spec jsonb NOT NULL CHECK (venfit.normalize_signal_spec(raw_spec) IS NOT NULL),
    base_month date NOT NULL CHECK (extract(day FROM base_month)=1),
    summary_id uuid,
    decision_ref text CHECK (btrim(decision_ref)<>''),
    CHECK ((summary_id IS NULL)=(decision_ref IS NULL)),
    FOREIGN KEY (summary_id,business_no) REFERENCES signal_group(summary_id,business_no),
    UNIQUE(object_key,row_no)
);
CREATE INDEX signal_pending_idx ON signal_inbox(inbox_id) WHERE summary_id IS NULL;

CREATE TABLE supply_signal (
    signal_row_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    customer_ref text NOT NULL CHECK (btrim(customer_ref)<>''),
    summary_id uuid NOT NULL REFERENCES signal_group,
    base_month date NOT NULL CHECK (EXTRACT(DAY FROM base_month)=1),
    last_reference_month date NOT NULL CHECK (EXTRACT(DAY FROM last_reference_month)=1 AND last_reference_month>=base_month),
    received_at timestamptz NOT NULL,
    first_inbox_id bigint NOT NULL REFERENCES signal_inbox,
    withdrawn_at timestamptz CHECK (withdrawn_at>=received_at),
    UNIQUE(customer_ref,summary_id)
);
CREATE INDEX supply_signal_group_idx ON supply_signal(summary_id) WHERE withdrawn_at IS NULL;

-- 외부 요청에는 내부 고객키·그룹키가 없다. 헤더에서 만든 가명, S3 최초 수신 시각과 키를 전달한다.
CREATE FUNCTION ingest_signals(p_customer text,payload jsonb,p_received_at timestamptz,p_object_key text)
RETURNS TABLE(accepted integer,stored integer,duplicates integer)
LANGUAGE plpgsql SET search_path=pg_catalog,venfit AS $$
DECLARE entry jsonb; i integer:=0; h text; m text;
BEGIN
    IF jsonb_typeof(payload) IS DISTINCT FROM 'object' OR
       jsonb_typeof(payload->'signals') IS DISTINCT FROM 'array' OR
       (payload-'signals')<>'{}'::jsonb THEN
        RAISE EXCEPTION 'invalid envelope' USING ERRCODE='22023';
    END IF;
    accepted:=jsonb_array_length(payload->'signals');
    IF accepted NOT BETWEEN 1 AND 500 THEN RAISE EXCEPTION 'invalid count' USING ERRCODE='22023'; END IF;
    h:=encode(sha256(convert_to(payload::text,'UTF8')),'hex');
    stored:=0;
    FOR entry IN SELECT value FROM jsonb_array_elements(payload->'signals') WITH ORDINALITY ORDER BY ordinality LOOP
        i:=i+1;
        m:=entry->>'base_month';
        IF jsonb_typeof(entry)<>'object'
           OR NOT (entry ?& ARRAY['business_no','item_name','spec','evidence','base_month'])
           OR (entry-ARRAY['business_no','item_name','spec','evidence','base_month'])<>'{}'::jsonb
           OR jsonb_typeof(entry->'business_no')<>'string' OR entry->>'business_no' !~ '^[0-9]{10}$'
           OR jsonb_typeof(entry->'item_name')<>'string' OR btrim(entry->>'item_name')=''
           OR entry->'evidence'<>'"goods_received"'::jsonb
           OR jsonb_typeof(entry->'base_month')<>'string' OR m !~ '^[0-9]{4}-(0[1-9]|1[0-2])$'
           OR left(m,4)='0000' OR venfit.normalize_signal_spec(entry->'spec') IS NULL THEN
            RAISE EXCEPTION 'invalid signal at %',i USING ERRCODE='22023';
        END IF;
        INSERT INTO signal_inbox(object_key,row_no,payload_hash,customer_ref,received_at,business_no,item_name,raw_spec,base_month)
        VALUES (p_object_key,i,h,p_customer,p_received_at,entry->>'business_no',entry->>'item_name',entry->'spec',(m||'-01')::date)
        ON CONFLICT (object_key,row_no) DO NOTHING;
        IF FOUND THEN stored:=stored+1;
        ELSIF NOT EXISTS (SELECT FROM signal_inbox WHERE object_key=p_object_key AND row_no=i
            AND payload_hash=h AND customer_ref=p_customer AND received_at=p_received_at) THEN
            RAISE EXCEPTION 'object replay conflict' USING ERRCODE='22023';
        END IF;
    END LOOP;
    duplicates:=accepted-stored;
    RETURN NEXT;
END;
$$;

-- 검증 통과 건만 배치가 호출한다. decision_ref는 규칙판·검증 근거 참조다.
CREATE FUNCTION confirm_signal(p_inbox bigint,p_group uuid,p_decision text)
RETURNS void LANGUAGE plpgsql SET search_path=pg_catalog,venfit AS $$
DECLARE r signal_inbox%ROWTYPE;
BEGIN
    SELECT * INTO STRICT r FROM signal_inbox WHERE inbox_id=p_inbox FOR UPDATE;
    IF p_group IS NULL OR p_decision IS NULL OR btrim(p_decision)='' THEN
        RAISE EXCEPTION 'missing decision' USING ERRCODE='22023';
    END IF;
    IF r.summary_id IS NOT NULL THEN
        IF r.summary_id<>p_group OR r.decision_ref<>p_decision THEN
            RAISE EXCEPTION 'conflicting decision' USING ERRCODE='22023';
        END IF;
        RETURN;
    END IF;
    UPDATE signal_inbox SET summary_id=p_group,decision_ref=p_decision WHERE inbox_id=p_inbox;
    INSERT INTO supply_signal AS s(customer_ref,summary_id,base_month,last_reference_month,received_at,first_inbox_id)
    VALUES (r.customer_ref,p_group,r.base_month,r.base_month,r.received_at,r.inbox_id)
    ON CONFLICT (customer_ref,summary_id) DO UPDATE SET
      last_reference_month=greatest(s.last_reference_month,excluded.last_reference_month),
      base_month=CASE WHEN (excluded.received_at,excluded.first_inbox_id)<(s.received_at,s.first_inbox_id)
                      THEN excluded.base_month ELSE s.base_month END,
      first_inbox_id=CASE WHEN (excluded.received_at,excluded.first_inbox_id)<(s.received_at,s.first_inbox_id)
                      THEN excluded.first_inbox_id ELSE s.first_inbox_id END,
      received_at=least(s.received_at,excluded.received_at)
    WHERE s.last_reference_month<excluded.last_reference_month
       OR (excluded.received_at,excluded.first_inbox_id)<(s.received_at,s.first_inbox_id);
END;
$$;

CREATE VIEW supply_signal_counts AS
SELECT g.summary_id,g.business_no,g.item_concept,g.spec_key,g.spec,count(DISTINCT s.customer_ref) AS distinct_customer_count
FROM supply_signal s JOIN signal_group g USING(summary_id)
JOIN customer_consent_current c USING(customer_ref)
WHERE c.action='GRANT' AND s.withdrawn_at IS NULL
GROUP BY g.summary_id;

CREATE VIEW supply_signal_distribution AS
SELECT g.summary_id,g.business_no,g.item_name,g.spec,'goods_received'::text AS evidence
FROM signal_group g JOIN supply_signal_counts c USING(summary_id)
-- 중앙 판정이 끝난 그룹은 동의 고객사 3곳 이상이면 별도 승인 없이 배포한다.
WHERE c.distinct_customer_count >= 3;



-- 기존 공개 자료 검증 판정. 개별 모델 공급을 추론하지 않는다.
CREATE TABLE supply_evidence (
    supply_evidence_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    business_no text NOT NULL REFERENCES business_registration (registration_no),
    item_concept text NOT NULL,
    spec jsonb NOT NULL CHECK (spec = venfit.normalize_signal_spec(spec)),
    spec_key text GENERATED ALWAYS AS (venfit.signal_spec_key(spec)) STORED NOT NULL,
    distinct_customer_count integer NOT NULL CHECK (distinct_customer_count >= 3),
    assessed_at timestamptz NOT NULL,
    withdrawn_at timestamptz,
    run_id bigint NOT NULL REFERENCES processing_run,
    evidence_id bigint NOT NULL REFERENCES evidence,
    CHECK (withdrawn_at >= assessed_at)
);
CREATE UNIQUE INDEX supply_evidence_current_idx
    ON supply_evidence (business_no, item_concept, spec_key)
    WHERE withdrawn_at IS NULL;

-- 공개 근거가 연결된 판정과 최신 집계를 대조한다. 0곳으로 사라진 조합도 제외된다.
-- 공개 근거 FK는 기존 데이터 검증 규칙이다. C-04의 고객사 수 조건과 분리한다.
CREATE VIEW supply_evidence_current AS
SELECT e.supply_evidence_id, e.business_no, e.item_concept, e.spec,
       e.assessed_at, e.evidence_id, e.run_id
FROM supply_evidence e JOIN supply_signal_counts c
  USING (business_no, item_concept, spec_key, spec)
WHERE e.withdrawn_at IS NULL AND c.distinct_customer_count >= 3;

-- v5.3의 게시 품목·원천 업체·실행별 검증 결과 중복 방지 기준을 유지한다.
CREATE UNIQUE INDEX listing_item_identity_uq ON listing_item (
    listing_id, (raw_model_name IS NULL), COALESCE(raw_model_name, ''),
    (raw_configuration IS NULL), COALESCE(raw_configuration, ''),
    (raw_model_name IS NULL AND raw_item_name IS NULL),
    (CASE WHEN raw_model_name IS NULL THEN COALESCE(raw_item_name, '') ELSE '' END)
);

CREATE UNIQUE INDEX source_vendor_identity_uq ON source_vendor (
    source_id, raw_vendor_name, (raw_registration_no IS NULL), COALESCE(raw_registration_no, '')
);

CREATE UNIQUE INDEX product_spec_run_uq ON product_spec (
    listing_item_id, run_id, graph_schema_version_id, spec_name, spec_type, spec_data
);

CREATE UNIQUE INDEX supply_relation_run_uq ON supply_relation (
    listing_item_id, run_id, source_vendor_id, role_code, (site_id IS NULL), COALESCE(site_id, 0)
);

CREATE UNIQUE INDEX certification_run_uq ON certification (
    vendor_id, run_id, certification_type, certification_name,
    (certificate_no IS NULL), COALESCE(certificate_no, ''),
    (site_id IS NULL), COALESCE(site_id, 0),
    (listing_item_id IS NULL), COALESCE(listing_item_id, 0),
    (product_id IS NULL), COALESCE(product_id, 0)
);

-- 중앙 배포 준비 영역과 C-02 공개 뷰. 원장과 같은 트랜잭션으로 설치한다.
-- 재배포 권한과 최신 검증 행을 확인한 배치만 c02_stage에 쓴다.
-- 배포 계정은 c02_wire에만 접근하고 search_path를 pg_catalog, c02_wire로 제한한다.
CREATE SCHEMA c02_stage;
SET LOCAL search_path = c02_stage, pg_catalog;

CREATE SCHEMA c02_wire;
CREATE TABLE source (
    source_id bigint PRIMARY KEY,
    source_name text NOT NULL
);
CREATE TABLE listing (
    listing_id bigint PRIMARY KEY,
    source_id bigint NOT NULL REFERENCES source,
    source_listing_key text NOT NULL,
    listing_url text,
    UNIQUE (source_id, source_listing_key),
    UNIQUE (source_id, listing_id),
    category_paths jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(category_paths) = 'array')
);
CREATE TABLE product (
    product_id bigint PRIMARY KEY
);
CREATE TABLE listing_item (
    listing_item_id bigint PRIMARY KEY,
    listing_id bigint NOT NULL REFERENCES listing,
    product_id bigint REFERENCES product,
    raw_item_name text,
    raw_model_name text,
    raw_configuration text,
    UNIQUE (listing_id, listing_item_id)
);
CREATE TABLE evidence (
    evidence_id bigint PRIMARY KEY,
    source_id bigint NOT NULL REFERENCES source,
    source_url text,
    captured_at timestamptz NOT NULL,
    locator text NOT NULL,
    listing_item_id bigint REFERENCES listing_item,
    UNIQUE (evidence_id, listing_item_id)
);
CREATE TABLE graph_schema_version (
    graph_schema_version_id bigint PRIMARY KEY,
    version_tag text NOT NULL UNIQUE
);
CREATE TABLE product_spec (
    product_spec_id bigint PRIMARY KEY,
    listing_item_id bigint NOT NULL REFERENCES listing_item,
    graph_schema_version_id bigint NOT NULL REFERENCES graph_schema_version,
    spec_name text NOT NULL,
    raw_value text NOT NULL,
    spec_type text NOT NULL CHECK (spec_type IN ('범주','수치')),
    spec_data jsonb NOT NULL CHECK (spec_data <> 'null'::jsonb),
    evidence_id bigint NOT NULL,
    FOREIGN KEY (evidence_id, listing_item_id) REFERENCES evidence (evidence_id, listing_item_id)
);
CREATE TABLE vendor (
    vendor_id bigint PRIMARY KEY,
    vendor_name text NOT NULL,
    evidence_id bigint NOT NULL REFERENCES evidence
);
CREATE TABLE business_registration (
    registration_no text PRIMARY KEY CONSTRAINT business_registration_no_10_digits CHECK (registration_no ~ '^[0-9]{10}$'),
    vendor_id bigint NOT NULL REFERENCES vendor,
    evidence_id bigint NOT NULL REFERENCES evidence
);
CREATE TABLE business_status (
    business_status_id bigint PRIMARY KEY,
    evidence_id bigint NOT NULL REFERENCES evidence,
    registration_no text NOT NULL REFERENCES business_registration,
    status_name text NOT NULL,
    checked_at timestamptz NOT NULL
);
CREATE TABLE source_vendor (
    source_vendor_id bigint PRIMARY KEY,
    source_id bigint NOT NULL REFERENCES source,
    vendor_id bigint REFERENCES vendor,
    raw_vendor_name text NOT NULL,
    UNIQUE (source_id, source_vendor_id),
    UNIQUE (source_vendor_id, vendor_id)
);
CREATE TABLE site (
    site_id bigint PRIMARY KEY,
    vendor_id bigint NOT NULL REFERENCES vendor,
    address text,
    is_head_office boolean,
    UNIQUE (vendor_id, site_id),
    evidence_id bigint NOT NULL REFERENCES evidence
);
CREATE TABLE supply_relation (
    supply_relation_id bigint PRIMARY KEY,
    evidence_id bigint NOT NULL,
    source_id bigint NOT NULL,
    listing_id bigint NOT NULL,
    listing_item_id bigint NOT NULL,
    source_vendor_id bigint NOT NULL,
    role_code text NOT NULL,
    vendor_id bigint,
    site_id bigint,
    FOREIGN KEY (source_id, listing_id) REFERENCES listing (source_id, listing_id),
    FOREIGN KEY (listing_id, listing_item_id) REFERENCES listing_item (listing_id, listing_item_id),
    FOREIGN KEY (source_id, source_vendor_id) REFERENCES source_vendor (source_id, source_vendor_id),
    FOREIGN KEY (source_vendor_id, vendor_id) REFERENCES source_vendor (source_vendor_id, vendor_id),
    FOREIGN KEY (vendor_id, site_id) REFERENCES site (vendor_id, site_id),
    FOREIGN KEY (evidence_id, listing_item_id) REFERENCES evidence (evidence_id, listing_item_id),
    CHECK (site_id IS NULL OR vendor_id IS NOT NULL)
);
CREATE TABLE site_capability (
    site_capability_id bigint PRIMARY KEY,
    evidence_id bigint NOT NULL REFERENCES evidence,
    site_id bigint NOT NULL REFERENCES site,
    process_name text,
    processable_material text,
    equipment_type text,
    equipment_spec text,
    inspection_equipment text,
    CHECK (num_nonnulls(process_name, processable_material, equipment_type,
                        equipment_spec, inspection_equipment) > 0)
);
CREATE TABLE certification (
    certification_id bigint PRIMARY KEY,
    evidence_id bigint NOT NULL REFERENCES evidence,
    vendor_id bigint NOT NULL REFERENCES vendor,
    certification_type text NOT NULL,
    certification_name text NOT NULL,
    certificate_no text,
    site_id bigint,
    listing_item_id bigint REFERENCES listing_item,
    product_id bigint REFERENCES product,
    CHECK (num_nonnulls(listing_item_id, product_id) <= 1),
    FOREIGN KEY (vendor_id, site_id) REFERENCES site (vendor_id, site_id),
    FOREIGN KEY (evidence_id, listing_item_id) REFERENCES evidence (evidence_id, listing_item_id)
);
CREATE TABLE financial_record (
    financial_record_id bigint PRIMARY KEY,
    evidence_id bigint NOT NULL REFERENCES evidence,
    vendor_id bigint NOT NULL REFERENCES vendor,
    period_start date NOT NULL,
    period_end date NOT NULL,
    amount_unit text NOT NULL,
    revenue numeric,
    operating_profit numeric,
    total_assets numeric,
    total_liabilities numeric,
    total_equity numeric,
    CHECK (period_start <= period_end)
);
CREATE TABLE expression (
    term_id uuid PRIMARY KEY CHECK (term_id::text ~ '^[0-9a-f-]{14}4[0-9a-f]{3}-[89ab]'),
    source_id bigint NOT NULL REFERENCES source,
    expression_type text NOT NULL CHECK (expression_type IN ('category','item','spec_name','spec_value')),
    raw_text text NOT NULL CHECK (btrim(raw_text) <> ''),
    context jsonb NOT NULL CHECK (jsonb_typeof(context) = 'object'),
    definition text NOT NULL CHECK (btrim(definition) <> ''),
    UNIQUE (source_id, expression_type, raw_text, context)
);
CREATE VIEW c02_wire.source AS SELECT
    p.source_id,
    p.source_name
FROM c02_stage.source p;

CREATE VIEW c02_wire.listing AS SELECT
    p.listing_id,
    p.source_id,
    p.source_listing_key,
    p.listing_url,
    p.category_paths::text AS category_paths
FROM c02_stage.listing p;

CREATE VIEW c02_wire.product AS SELECT
    p.product_id
FROM c02_stage.product p;

CREATE VIEW c02_wire.listing_item AS SELECT
    p.listing_item_id,
    p.listing_id,
    p.product_id,
    p.raw_item_name,
    p.raw_model_name,
    p.raw_configuration
FROM c02_stage.listing_item p;

CREATE VIEW c02_wire.evidence AS SELECT
    p.evidence_id,
    p.source_id,
    p.source_url,
    p.captured_at,
    p.locator,
    p.listing_item_id
FROM c02_stage.evidence p;

CREATE VIEW c02_wire.graph_schema_version AS SELECT
    p.graph_schema_version_id,
    p.version_tag
FROM c02_stage.graph_schema_version p;

CREATE VIEW c02_wire.product_spec AS SELECT
    p.product_spec_id,
    p.listing_item_id,
    p.graph_schema_version_id,
    p.spec_name,
    p.raw_value,
    p.spec_type,
    p.spec_data::text AS spec_data,
    p.evidence_id
FROM c02_stage.product_spec p;

CREATE VIEW c02_wire.vendor AS SELECT
    p.vendor_id,
    p.vendor_name,
    p.evidence_id
FROM c02_stage.vendor p;

CREATE VIEW c02_wire.business_registration AS SELECT
    p.registration_no,
    p.vendor_id,
    p.evidence_id
FROM c02_stage.business_registration p;

CREATE VIEW c02_wire.business_status AS SELECT
    p.business_status_id,
    p.evidence_id,
    p.registration_no,
    p.status_name,
    p.checked_at
FROM c02_stage.business_status p;

CREATE VIEW c02_wire.source_vendor AS SELECT
    p.source_vendor_id,
    p.source_id,
    p.vendor_id,
    p.raw_vendor_name
FROM c02_stage.source_vendor p;

CREATE VIEW c02_wire.site AS SELECT
    p.site_id,
    p.vendor_id,
    p.address,
    p.is_head_office,
    p.evidence_id
FROM c02_stage.site p;

CREATE VIEW c02_wire.supply_relation AS SELECT
    p.supply_relation_id,
    p.evidence_id,
    p.source_id,
    p.listing_id,
    p.listing_item_id,
    p.source_vendor_id,
    p.role_code,
    p.vendor_id,
    p.site_id
FROM c02_stage.supply_relation p;

CREATE VIEW c02_wire.site_capability AS SELECT
    p.site_capability_id,
    p.evidence_id,
    p.site_id,
    p.process_name,
    p.processable_material,
    p.equipment_type,
    p.equipment_spec,
    p.inspection_equipment
FROM c02_stage.site_capability p;

CREATE VIEW c02_wire.certification AS SELECT
    p.certification_id,
    p.evidence_id,
    p.vendor_id,
    p.certification_type,
    p.certification_name,
    p.certificate_no,
    p.site_id,
    p.listing_item_id,
    p.product_id
FROM c02_stage.certification p;

CREATE VIEW c02_wire.financial_record AS SELECT
    p.financial_record_id,
    p.evidence_id,
    p.vendor_id,
    p.period_start,
    p.period_end,
    p.amount_unit,
    p.revenue::text AS revenue,
    p.operating_profit::text AS operating_profit,
    p.total_assets::text AS total_assets,
    p.total_liabilities::text AS total_liabilities,
    p.total_equity::text AS total_equity
FROM c02_stage.financial_record p;

CREATE VIEW c02_wire.expression AS SELECT
    p.term_id::text AS term_id,
    p.source_id,
    p.expression_type,
    p.raw_text,
    p.context::text AS context,
    p.definition
FROM c02_stage.expression p;

CREATE VIEW c02_wire.supply_summary AS
SELECT summary_id::text AS summary_id,business_no,item_name,spec::text AS spec,evidence
FROM venfit.supply_signal_distribution;

-- 전체 승인 목록으로 17개 준비 표를 원자적으로 교체한다. 승인 목록의 행 단위 검토는 배치 책임이다.
-- 공개 신호는 동의 기준을 반영한 별도 뷰에서 읽는다.
CREATE FUNCTION c02_stage.refresh_approved(ids jsonb) RETURNS void
LANGUAGE plpgsql SET search_path=pg_catalog AS $$
BEGIN
    IF jsonb_typeof(ids) IS DISTINCT FROM 'object' OR (ids-ARRAY['source','listing','product','listing_item','evidence','graph_schema_version','product_spec','vendor','business_registration','business_status','source_vendor','site','supply_relation','site_capability','certification','financial_record','expression'])<>'{}'::jsonb THEN RAISE EXCEPTION 'invalid approval keys'; END IF;
    IF jsonb_typeof(ids->'source') IS DISTINCT FROM 'array' THEN RAISE EXCEPTION 'missing approval list source'; END IF;
    IF jsonb_typeof(ids->'listing') IS DISTINCT FROM 'array' THEN RAISE EXCEPTION 'missing approval list listing'; END IF;
    IF jsonb_typeof(ids->'product') IS DISTINCT FROM 'array' THEN RAISE EXCEPTION 'missing approval list product'; END IF;
    IF jsonb_typeof(ids->'listing_item') IS DISTINCT FROM 'array' THEN RAISE EXCEPTION 'missing approval list listing_item'; END IF;
    IF jsonb_typeof(ids->'evidence') IS DISTINCT FROM 'array' THEN RAISE EXCEPTION 'missing approval list evidence'; END IF;
    IF jsonb_typeof(ids->'graph_schema_version') IS DISTINCT FROM 'array' THEN RAISE EXCEPTION 'missing approval list graph_schema_version'; END IF;
    IF jsonb_typeof(ids->'product_spec') IS DISTINCT FROM 'array' THEN RAISE EXCEPTION 'missing approval list product_spec'; END IF;
    IF jsonb_typeof(ids->'vendor') IS DISTINCT FROM 'array' THEN RAISE EXCEPTION 'missing approval list vendor'; END IF;
    IF jsonb_typeof(ids->'business_registration') IS DISTINCT FROM 'array' THEN RAISE EXCEPTION 'missing approval list business_registration'; END IF;
    IF jsonb_typeof(ids->'business_status') IS DISTINCT FROM 'array' THEN RAISE EXCEPTION 'missing approval list business_status'; END IF;
    IF jsonb_typeof(ids->'source_vendor') IS DISTINCT FROM 'array' THEN RAISE EXCEPTION 'missing approval list source_vendor'; END IF;
    IF jsonb_typeof(ids->'site') IS DISTINCT FROM 'array' THEN RAISE EXCEPTION 'missing approval list site'; END IF;
    IF jsonb_typeof(ids->'supply_relation') IS DISTINCT FROM 'array' THEN RAISE EXCEPTION 'missing approval list supply_relation'; END IF;
    IF jsonb_typeof(ids->'site_capability') IS DISTINCT FROM 'array' THEN RAISE EXCEPTION 'missing approval list site_capability'; END IF;
    IF jsonb_typeof(ids->'certification') IS DISTINCT FROM 'array' THEN RAISE EXCEPTION 'missing approval list certification'; END IF;
    IF jsonb_typeof(ids->'financial_record') IS DISTINCT FROM 'array' THEN RAISE EXCEPTION 'missing approval list financial_record'; END IF;
    IF jsonb_typeof(ids->'expression') IS DISTINCT FROM 'array' THEN RAISE EXCEPTION 'missing approval list expression'; END IF;
    LOCK TABLE c02_stage.source IN SHARE ROW EXCLUSIVE MODE;
    DELETE FROM c02_stage.expression;
    DELETE FROM c02_stage.financial_record;
    DELETE FROM c02_stage.certification;
    DELETE FROM c02_stage.site_capability;
    DELETE FROM c02_stage.supply_relation;
    DELETE FROM c02_stage.site;
    DELETE FROM c02_stage.source_vendor;
    DELETE FROM c02_stage.business_status;
    DELETE FROM c02_stage.business_registration;
    DELETE FROM c02_stage.vendor;
    DELETE FROM c02_stage.product_spec;
    DELETE FROM c02_stage.graph_schema_version;
    DELETE FROM c02_stage.evidence;
    DELETE FROM c02_stage.listing_item;
    DELETE FROM c02_stage.product;
    DELETE FROM c02_stage.listing;
    DELETE FROM c02_stage.source;
    INSERT INTO c02_stage.source (source_id, source_name)
    SELECT source_id, source_name FROM venfit.source AS a WHERE a.source_id::text IN (SELECT jsonb_array_elements_text(ids->'source'));
    IF (SELECT count(*) FROM c02_stage.source)<>jsonb_array_length(ids->'source') THEN RAISE EXCEPTION 'invalid or duplicate PK source'; END IF;
    INSERT INTO c02_stage.listing (listing_id, source_id, source_listing_key, listing_url, category_paths)
    SELECT listing_id, source_id, source_listing_key, listing_url, category_paths FROM venfit.listing AS a WHERE a.listing_id::text IN (SELECT jsonb_array_elements_text(ids->'listing'));
    IF (SELECT count(*) FROM c02_stage.listing)<>jsonb_array_length(ids->'listing') THEN RAISE EXCEPTION 'invalid or duplicate PK listing'; END IF;
    INSERT INTO c02_stage.product (product_id)
    SELECT product_id FROM venfit.product AS a WHERE a.product_id::text IN (SELECT jsonb_array_elements_text(ids->'product'));
    IF (SELECT count(*) FROM c02_stage.product)<>jsonb_array_length(ids->'product') THEN RAISE EXCEPTION 'invalid or duplicate PK product'; END IF;
    INSERT INTO c02_stage.listing_item (listing_item_id, listing_id, product_id, raw_item_name, raw_model_name, raw_configuration)
    SELECT listing_item_id, listing_id, product_id, raw_item_name, raw_model_name, raw_configuration FROM venfit.listing_item AS a WHERE a.listing_item_id::text IN (SELECT jsonb_array_elements_text(ids->'listing_item'));
    IF (SELECT count(*) FROM c02_stage.listing_item)<>jsonb_array_length(ids->'listing_item') THEN RAISE EXCEPTION 'invalid or duplicate PK listing_item'; END IF;
    INSERT INTO c02_stage.evidence (evidence_id, source_id, source_url, captured_at, locator, listing_item_id)
    SELECT evidence_id, source_id, source_url, captured_at, locator, listing_item_id FROM venfit.evidence AS a WHERE a.evidence_id::text IN (SELECT jsonb_array_elements_text(ids->'evidence'));
    IF (SELECT count(*) FROM c02_stage.evidence)<>jsonb_array_length(ids->'evidence') THEN RAISE EXCEPTION 'invalid or duplicate PK evidence'; END IF;
    INSERT INTO c02_stage.graph_schema_version (graph_schema_version_id, version_tag)
    SELECT graph_schema_version_id, version_tag FROM venfit.graph_schema_version AS a WHERE a.graph_schema_version_id::text IN (SELECT jsonb_array_elements_text(ids->'graph_schema_version'));
    IF (SELECT count(*) FROM c02_stage.graph_schema_version)<>jsonb_array_length(ids->'graph_schema_version') THEN RAISE EXCEPTION 'invalid or duplicate PK graph_schema_version'; END IF;
    INSERT INTO c02_stage.product_spec (product_spec_id, listing_item_id, graph_schema_version_id, spec_name, raw_value, spec_type, spec_data, evidence_id)
    SELECT product_spec_id, listing_item_id, graph_schema_version_id, spec_name, raw_value, spec_type, spec_data, evidence_id FROM venfit.product_spec AS a WHERE a.product_spec_id::text IN (SELECT jsonb_array_elements_text(ids->'product_spec'));
    IF (SELECT count(*) FROM c02_stage.product_spec)<>jsonb_array_length(ids->'product_spec') THEN RAISE EXCEPTION 'invalid or duplicate PK product_spec'; END IF;
    INSERT INTO c02_stage.vendor (vendor_id, vendor_name, evidence_id)
    SELECT vendor_id, vendor_name, evidence_id FROM venfit.vendor AS a WHERE a.vendor_id::text IN (SELECT jsonb_array_elements_text(ids->'vendor'));
    IF (SELECT count(*) FROM c02_stage.vendor)<>jsonb_array_length(ids->'vendor') THEN RAISE EXCEPTION 'invalid or duplicate PK vendor'; END IF;
    INSERT INTO c02_stage.business_registration (registration_no, vendor_id, evidence_id)
    SELECT registration_no, vendor_id, evidence_id FROM venfit.business_registration AS a WHERE a.registration_no::text IN (SELECT jsonb_array_elements_text(ids->'business_registration'));
    IF (SELECT count(*) FROM c02_stage.business_registration)<>jsonb_array_length(ids->'business_registration') THEN RAISE EXCEPTION 'invalid or duplicate PK business_registration'; END IF;
    INSERT INTO c02_stage.business_status (business_status_id, evidence_id, registration_no, status_name, checked_at)
    SELECT business_status_id, evidence_id, registration_no, status_name, checked_at FROM venfit.business_status AS a WHERE a.business_status_id::text IN (SELECT jsonb_array_elements_text(ids->'business_status'));
    IF (SELECT count(*) FROM c02_stage.business_status)<>jsonb_array_length(ids->'business_status') THEN RAISE EXCEPTION 'invalid or duplicate PK business_status'; END IF;
    INSERT INTO c02_stage.source_vendor (source_vendor_id, source_id, vendor_id, raw_vendor_name)
    SELECT source_vendor_id, source_id, vendor_id, raw_vendor_name FROM venfit.source_vendor AS a WHERE a.source_vendor_id::text IN (SELECT jsonb_array_elements_text(ids->'source_vendor'));
    IF (SELECT count(*) FROM c02_stage.source_vendor)<>jsonb_array_length(ids->'source_vendor') THEN RAISE EXCEPTION 'invalid or duplicate PK source_vendor'; END IF;
    INSERT INTO c02_stage.site (site_id, vendor_id, address, is_head_office, evidence_id)
    SELECT site_id, vendor_id, address, is_head_office, evidence_id FROM venfit.site AS a WHERE a.site_id::text IN (SELECT jsonb_array_elements_text(ids->'site'));
    IF (SELECT count(*) FROM c02_stage.site)<>jsonb_array_length(ids->'site') THEN RAISE EXCEPTION 'invalid or duplicate PK site'; END IF;
    INSERT INTO c02_stage.supply_relation (supply_relation_id, evidence_id, source_id, listing_id, listing_item_id, source_vendor_id, role_code, vendor_id, site_id)
    SELECT supply_relation_id, evidence_id, source_id, listing_id, listing_item_id, source_vendor_id, role_code, vendor_id, site_id FROM venfit.supply_relation AS a WHERE a.supply_relation_id::text IN (SELECT jsonb_array_elements_text(ids->'supply_relation'));
    IF (SELECT count(*) FROM c02_stage.supply_relation)<>jsonb_array_length(ids->'supply_relation') THEN RAISE EXCEPTION 'invalid or duplicate PK supply_relation'; END IF;
    INSERT INTO c02_stage.site_capability (site_capability_id, evidence_id, site_id, process_name, processable_material, equipment_type, equipment_spec, inspection_equipment)
    SELECT site_capability_id, evidence_id, site_id, process_name, processable_material, equipment_type, equipment_spec, inspection_equipment FROM venfit.site_capability AS a WHERE a.site_capability_id::text IN (SELECT jsonb_array_elements_text(ids->'site_capability'));
    IF (SELECT count(*) FROM c02_stage.site_capability)<>jsonb_array_length(ids->'site_capability') THEN RAISE EXCEPTION 'invalid or duplicate PK site_capability'; END IF;
    INSERT INTO c02_stage.certification (certification_id, evidence_id, vendor_id, certification_type, certification_name, certificate_no, site_id, listing_item_id, product_id)
    SELECT certification_id, evidence_id, vendor_id, certification_type, certification_name, certificate_no, site_id, listing_item_id, product_id FROM venfit.certification AS a WHERE a.certification_id::text IN (SELECT jsonb_array_elements_text(ids->'certification'));
    IF (SELECT count(*) FROM c02_stage.certification)<>jsonb_array_length(ids->'certification') THEN RAISE EXCEPTION 'invalid or duplicate PK certification'; END IF;
    INSERT INTO c02_stage.financial_record (financial_record_id, evidence_id, vendor_id, period_start, period_end, amount_unit, revenue, operating_profit, total_assets, total_liabilities, total_equity)
    SELECT financial_record_id, evidence_id, vendor_id, period_start, period_end, amount_unit, revenue, operating_profit, total_assets, total_liabilities, total_equity FROM venfit.financial_record AS a WHERE a.financial_record_id::text IN (SELECT jsonb_array_elements_text(ids->'financial_record'));
    IF (SELECT count(*) FROM c02_stage.financial_record)<>jsonb_array_length(ids->'financial_record') THEN RAISE EXCEPTION 'invalid or duplicate PK financial_record'; END IF;
    INSERT INTO c02_stage.expression (term_id, source_id, expression_type, raw_text, context, definition)
    SELECT term_id, source_id, expression_type, raw_text, context, definition FROM venfit.expression AS a WHERE a.term_id::text IN (SELECT jsonb_array_elements_text(ids->'expression'));
    IF (SELECT count(*) FROM c02_stage.expression)<>jsonb_array_length(ids->'expression') THEN RAISE EXCEPTION 'invalid or duplicate PK expression'; END IF;
END;
$$;
REVOKE EXECUTE ON FUNCTION c02_stage.refresh_approved(jsonb) FROM PUBLIC;
