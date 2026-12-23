-- LLM 호출 틀(common/llm.py)이 쓰는 테이블

-- 하루 호출 수. 임베딩, 대체 모델, 재시도를 모두 합친다. 날짜는 서울 기준
create table llm_call_days (
    day date primary key,
    calls integer not null check (calls > 0)
);

-- 받은 결과. 같은 요청은 다시 부르지 않고 여기서 꺼낸다
create table llm_results (
    request_hash text primary key,
    model_id text not null, -- 실제로 답한 모델. 대체 모델일 수 있다
    result jsonb not null,
    input_tokens integer not null,
    output_tokens integer not null,
    created_at timestamptz not null default now()
);

create index llm_results_model_id_idx on llm_results (model_id);
