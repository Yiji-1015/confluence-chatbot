# Confluence RAG Chatbot

Confluence 문서를 수집해 Elasticsearch에 색인하고, 하이브리드 검색 결과를 근거로 답변하는 사내 문서 챗봇입니다.

![노트북 고장 문의처를 묻고 출처와 함께 답변을 받은 화면](docs/images/chat-demo.png)

*화면 속 문서는 시연용으로 만든 가상 문서입니다.*

## 기술 스택

| 영역 | 기술 |
|---|---|
| 백엔드 | Java 21, Spring Boot 4, Spring Data JPA, Flyway |
| AI 서버 | Python 3.12, FastAPI |
| 검색 | Elasticsearch 8.15 (Nori, kNN) |
| 데이터 | PostgreSQL 16, Redis 7 |
| LLM | LiteLLM, DeepSeek, OpenAI (GPT-4o, 임베딩) |
| 모니터링 | Prometheus, Grafana, Langfuse |
| 실행 환경 | Docker Compose |

Spring Boot는 대화방과 대화 기록을 관리하고 AI 서버를 호출합니다. 문서 검색과 답변 생성은 FastAPI가 맡습니다.

## 구성

```mermaid
flowchart LR
    User[사용자] --> Backend[Spring Boot]
    Backend --> Redis[(Redis)]
    Backend --> Postgres[(PostgreSQL)]
    Backend --> AI[FastAPI AI Engine]
    AI --> ES[(Elasticsearch)]
    AI --> LiteLLM[LiteLLM]
    LiteLLM --> LLM[LLM / Embedding API]
```

| 계층 | Compose 파일 | 서비스 |
|---|---|---|
| Core | `docker-compose.yml` | PostgreSQL, Redis |
| Search | `docker-compose.search.yml` | Elasticsearch, Kibana |
| Gateway | `docker-compose.obs.yml` | LiteLLM |
| App | `docker-compose.app.yml` | FastAPI, Spring Boot |

답변에는 근거로 쓴 Confluence 문서의 출처를 함께 보여줍니다.

## 신경 쓴 부분

### 1. 표와 첨부파일을 살리는 문서 파싱

사내 문서는 중요한 내용이 표에 들어 있는 경우가 많은데, 태그만 지우면 어떤 값이 어느 항목의 것인지 알 수 없게 됩니다.

- 병합된 셀을 풀어 열이 밀리지 않게 한 뒤 마크다운 표로 바꿉니다.
- 빈칸이 있거나 한 줄뿐인 표도 내용이 빠지지 않게 처리합니다.
- 본문 없이 첨부파일만 있는 문서도 파일 이름으로 찾을 수 있습니다.

예를 들어 "개발" 칸이 두 줄로 병합된 표는 이렇게 바뀝니다.

```text
| 팀 | 담당 | 비고 |
| --- | --- | --- |
| 개발 | A | 주 |
| 개발 | B | 부 |
```

### 2. 한국어 하이브리드 검색

단어가 일치하는 문서를 찾는 BM25와 뜻이 비슷한 문서를 찾는 벡터 검색을 함께 씁니다.

- 한국어 형태소 분석기(Nori)로 조사와 어미를 빼서 "알려줘" 같은 말이 순위를 흔들지 않게 했습니다.
- 처음에는 두 점수를 0~1로 정규화해 더했습니다. 그런데 점수 폭이 좁은 벡터 쪽의 작은 차이가 크게 부풀려져서, 점수 대신 순위를 합치는 RRF로 바꿨습니다.
- 한 문서가 결과를 독차지하지 않도록 서로 다른 문서 5개를 고릅니다.

사람이 정답을 확정한 30문항으로 두 방식을 비교했습니다.

| 방식 | Recall@5 | MRR@5 |
|---|---|---|
| 정규화 후 가중합 (BM25 4 : 벡터 6) | 0.667 | **0.628** |
| RRF (현재) | **0.733** | 0.603 |

RRF는 정답 문서를 5위 안에 더 많이 넣었고, 가중합은 정답을 조금 더 앞에 놓았습니다. 이 챗봇은 상위 5개 문서를 모두 LLM에 넘겨 답을 만들기 때문에, 정답이 몇 번째인지보다 5개 안에 들어오는지가 더 중요합니다. 그래서 Recall@5를 우선해 RRF를 선택했습니다.

다만 문항이 적어 어느 쪽이 확실히 낫다고 단정하지는 않습니다. 자세한 조건과 한계는 [검색 설계](docs/RETRIEVAL.md)와 [검색 평가](docs/EVALUATION.md)에 있습니다.

### 3. 이어지는 질문 처리 (멀티턴)

"그건 며칠까지야?"라고만 물으면 무엇을 찾아야 할지 알 수 없습니다.

- 검색할 때는 직전 질문을 앞에 붙여 주제를 되살리고, 답변을 만들 때는 원래 질문과 최근 5턴의 대화를 씁니다.
- 최근 대화는 Redis에서 읽습니다. 30분이 지나 사라졌으면 PostgreSQL에서 복원합니다.
- 질문을 다시 써주는 LLM 호출을 추가하지 않아 비용과 지연이 늘지 않습니다. 대신 주제가 갑자기 바뀌면 직전 질문이 검색을 방해할 수 있습니다.

### 4. 바뀐 문서만 다시 색인하기

- 수정 시각을 비교해 새로 생기거나 바뀐 문서만 다시 임베딩합니다.
- Confluence에서 삭제된 문서는 검색 결과에서도 지웁니다.
- 문서 목록을 끝까지 받지 못하면 아무것도 지우지 않습니다. 일부만 받은 목록으로 비교하면 멀쩡한 문서까지 삭제된 것으로 보이기 때문입니다.

### 5. 모델 장애 시 자동 전환

- 모든 모델 호출은 LiteLLM을 거칩니다. 답변 모델이 응답하지 못하면 재시도한 뒤 다른 모델로 넘어갑니다. (DeepSeek → GPT-4o mini, GPT-4o → DeepSeek)
- 임베딩 모델은 일부러 전환하지 않습니다. 모델이 바뀌면 이미 색인된 벡터와 비교할 수 없기 때문입니다.

### 6. 역할별로 나눈 Docker Compose

- 저장소, 검색, 모델 게이트웨이, 앱, 모니터링을 파일 5개로 나눴습니다. 모니터링을 빼고 켜도 챗봇은 그대로 동작합니다.
- 헬스체크로 시작 순서를 맞췄습니다. PostgreSQL과 Redis가 준비된 뒤에 백엔드가 켜지고, Elasticsearch는 인증서가 만들어진 뒤에 켜집니다.
- 계속 실행되는 컨테이너마다 메모리 상한을 두어, 하나가 메모리를 다 써서 나머지까지 멈추는 일을 줄였습니다.

> 이 저장소에는 실제 문서와 평가 문항이 들어 있지 않습니다. 직접 쓰는 Confluence를 연결해 실행하세요.

## 실행

1. 저장소 루트에 `.env`를 준비합니다.
2. 전체 서비스를 시작합니다.

```bash
docker compose \
  -f docker-compose.yml \
  -f docker-compose.search.yml \
  -f docker-compose.obs.yml \
  -f docker-compose.app.yml \
  up -d --build
```

3. Confluence 문서를 색인합니다.

```bash
docker exec -it rag-ai-server python -m scripts.ingest
```

4. `http://localhost:8080`에서 사용합니다.

주요 상태 확인:

```bash
curl http://localhost:8000/internal/health
```

## 주요 환경 변수

| 변수 | 용도 |
|---|---|
| `CONFLUENCE_BASE_URL` | Confluence 주소 |
| `CONFLUENCE_SPACE_KEY` | 색인할 Space 키 |
| `CONFLUENCE_EMAIL` | Confluence 계정 이메일 |
| `CONFLUENCE_API_TOKEN` | Confluence API 토큰 |
| `ELASTIC_PASSWORD` | Elasticsearch 비밀번호 |
| `LITELLM_BASE_URL` | LiteLLM 주소 |
| `OPENAI_API_KEY` | 임베딩 모델 호출 |
| `DEEPSEEK_API_KEY` | 기본 답변 모델 호출 |

검색·생성 튜닝 변수(`RETRIEVAL_TOP_K`, `RRF_K`, `LLM_TEMPERATURE` 등)는
`.env.example`의 주석을 참고합니다. 재색인 없이 재시작만으로 반영됩니다.

실제 비밀값은 Git에 커밋하지 않습니다.

## 디렉터리

```text
ai-server/      FastAPI, 수집, 검색, LLM 파이프라인
backend/        Spring Boot API, 세션, Web UI
elasticsearch/  Nori 포함 Elasticsearch 이미지
litellm/        LiteLLM 모델 라우팅 설정
docs/           운영·설계 문서
notebooks/      파서와 검색 실험
```

자세한 내용은 `docs/ARCHITECTURE.md`, `docs/RETRIEVAL.md`, `docs/EVALUATION.md`, `docs/COMMANDS.md`, `docs/ELASTICSEARCH.md`를 참고합니다.
