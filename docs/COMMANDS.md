# 명령어

## 전체 실행

```bash
docker compose \
  -f docker-compose.yml \
  -f docker-compose.search.yml \
  -f docker-compose.obs.yml \
  -f docker-compose.app.yml \
  -f docker-compose.monitoring.yml \
  up -d --build
```

## 계층별 실행

```bash
docker compose up -d
docker compose -f docker-compose.yml -f docker-compose.search.yml up -d
docker compose -f docker-compose.yml -f docker-compose.obs.yml up -d
docker compose -f docker-compose.yml -f docker-compose.app.yml up -d --build
docker compose -f docker-compose.yml -f docker-compose.monitoring.yml up -d
```

모니터링 계층은 단독으로 올려도 된다. Prometheus의 ai-server·backend 타겟만 DOWN이고
cAdvisor 지표와 Grafana 대시보드는 그대로 뜬다.

## 문서 색인

```bash
docker exec -it rag-ai-server python -m scripts.ingest --limit 10
docker exec -it rag-ai-server python -m scripts.ingest
docker exec -it rag-ai-server python -m scripts.ingest --force
docker exec -it rag-ai-server python -m scripts.ingest --category "개발/운영"
```

### Confluence API 없이 내보내기 사본으로 색인

API 토큰이 없어도 파서·청킹·임베딩을 바꿔 다시 색인할 수 있도록 로컬 사본
(`confluence_export/`: `index.csv` + `html/`)을 원본으로 읽는다. 이 폴더는 회사 문서라
git에 올리지 않으며, `docker-compose.app.yml`에서 `/app/confluence_export`로 읽기 전용
마운트한다. 마운트를 추가한 뒤 처음 실행할 때는 컨테이너를 다시 만들어야 한다.

```bash
docker compose -f docker-compose.yml -f docker-compose.search.yml -f docker-compose.obs.yml -f docker-compose.app.yml up -d --no-deps --no-build ai-server
```

```bash
docker exec -it rag-ai-server python -m scripts.ingest --from-export /app/confluence_export --limit 5 --index-name confluence-export-test
docker exec -it rag-ai-server python -m scripts.ingest --from-export /app/confluence_export --index-name confluence-openai-v4
```

- 삭제 정리(prune)는 항상 건너뛴다. 사본에는 Confluence의 현재 문서 id 목록이 없어서,
  비교하면 내보낸 뒤에 생긴 문서가 전부 삭제 대상으로 잡힌다.
- `--category`는 `index.csv`의 category(대분류) 열로 거른다.
- `--index-name`을 주면 별칭 없이 그 이름으로 인덱스를 만들고 거기에만 쓴다.
  지정하지 않으면 운영 별칭(`confluence-current`)에 쓰므로, 새 파서·청킹으로 다시
  만들 때는 새 인덱스에 색인하고 검증한 다음 별칭을 옮긴다.
- Git Bash에서 실행하면 `/app/...` 경로가 Windows 경로로 바뀐다. 앞에
  `MSYS_NO_PATHCONV=1`을 붙이거나 PowerShell에서 실행한다.

## 검색 방식 비교 (Recall@5, MRR@5)

예전 가중치 방식(키워드 4 : 의미 6)과 지금의 RRF를 같은 문항으로 비교한다.
문항 파일 형식은 `docs/EVALUATION.md`에 있다.

```bash
docker exec rag-ai-server python -m evaluation.compare_methods

# 서버 없이 계산식만 확인
docker exec rag-ai-server python -m evaluation.compare_methods --self-check
```

결과는 `eval-results/retrieval_날짜_시각.csv` / `.json`으로 남는다.
질문과 문서 제목이 들어 있으니 git에 올리지 않는다.

## 상태 확인

```bash
docker compose ps
curl http://localhost:8000/internal/health
curl -s http://localhost:9090/api/v1/targets | grep -o '"health":"[a-z]*"'
curl -s http://localhost:3000/api/health
curl -k -u "elastic:$(grep -m1 '^ELASTIC_PASSWORD=' .env | cut -d= -f2-)" "https://localhost:9200/_cluster/health?pretty"
```

## Elasticsearch 비밀번호

`ELASTIC_PASSWORD`는 **클러스터 최초 부트스트랩 때만** 적용된다. 이미 만들어진 클러스터는
데이터 볼륨에 저장된 비밀번호를 계속 쓰므로, `.env`만 바꾸고 컨테이너를 재생성하면
ai-server가 인증에 실패한다(401).

이미 뜬 클러스터의 비밀번호를 바꾸려면 API로 직접 변경한다.

```bash
NEW_PW=$(grep -m1 '^ELASTICSEARCH_PASSWORD=' .env | cut -d= -f2-) && docker exec rag-elasticsearch curl -sk -u elastic:rag-password -X POST "https://localhost:9200/_security/user/elastic/_password" -H "Content-Type: application/json" -d "{\"password\":\"$NEW_PW\"}"
```

`.env`에 값이 없으면 compose 기본값 `rag-password`가 쓰인다. 공개 저장소에 노출된
값이므로 로컬 개발 외의 환경에서는 반드시 바꾼다.

## 로그

```bash
docker logs -f rag-postgres
docker logs -f rag-redis
docker logs -f rag-elasticsearch
docker logs -f rag-litellm
docker logs -f rag-ai-server
docker logs -f rag-backend
```

## 로컬 개발

```bash
cd ai-server
python -m uvicorn app.main:app --reload --port 8000
```

```bash
cd backend
./gradlew bootRun
```

호스트에서 직접 띄워도 Prometheus 설정은 건드리지 않아도 된다. 타겟이
`host.docker.internal`로 잡혀 있어 컨테이너 실행과 호스트 실행 양쪽에 그대로 닿는다.
근거는 `monitoring/prometheus/prometheus.yml` 상단 주석 참고.

컨테이너로 돌던 서비스를 호스트로 옮길 때는 포트가 겹치므로 해당 컨테이너만 내린다.

```bash
docker compose -f docker-compose.yml -f docker-compose.app.yml stop backend
```

Windows에서는 `./gradlew` 대신 `gradlew.bat`을 사용합니다.
