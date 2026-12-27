"""
예전 결합 방식(가중치 4:6)과 지금 방식(RRF)을 같은 문항으로 비교한다. 점수는 Recall@5와 MRR@5 두 개뿐이다.
LLM 채점은 쓰지 않는다. 정답 문서가 몇 번째에 나왔는지 세기만 한다.

  Recall@5  정답 문서 중 상위 5개 문서 안에 든 비율 (정답이 2개인데 1개만 들면 0.5)
  MRR@5     가장 먼저 나온 정답 문서의 1/순위 (1등이면 1, 2등이면 0.5, 5등 밖이면 0)

문항은 엑셀의 '내 질문' 시트에서 읽는다. 정답 칸에는 문서 제목이나 문서 번호를 적는다.
정답이 여러 개면 줄바꿈이나 세미콜론(;)으로 나눈다.

공정성: 질문마다 키워드 후보와 의미 후보를 한 번만 조회하고, 두 방식이 그 같은 후보를
순서만 다르게 매긴다. RRF 점수는 챗봇(es_client.py)과 같은 함수로 계산한다.

실행:
    docker exec rag-ai-server python -m evaluation.compare_methods

서버 없이 계산식만 확인:
    docker exec rag-ai-server python -m evaluation.compare_methods --self-check
"""
import argparse
import csv
import json
import re
import sys
import zipfile
from datetime import datetime
from pathlib import Path
from xml.etree import ElementTree

from app.config import settings
from app.llm.litellm_client import embed_texts
from app.retrieval.es_client import (
    _BM25_FIELDS,
    _SEARCH_SOURCE_FIELDS,
    _rrf_scores,
    get_es_client,
)

METHODS = {
    "weighted_46": "가중치 4:6 (예전)",
    "rrf": "RRF (지금)",
}
# 예전 방식의 (키워드, 의미) 비율. 점수를 0~1로 맞춘 뒤 이 비율로 더한다.
WEIGHT_BM25, WEIGHT_KNN = 0.4, 0.6

TOP_K = 5  # 지표 이름이 @5라서 설정값과 무관하게 고정한다.

QUESTIONS_FILE = Path("/app/confluence_export/평가_정답확인.xlsx")
QUESTIONS_SHEET = "내 질문"
OUT_DIR = Path("/app/eval-results")


# ── 1. 문항 읽기 ──────────────────────────────────────────────

def read_sheet(path, sheet_name):
    """
    엑셀 시트 하나를 {열 문자: 값} 행 목록으로 읽는다.
    서버 이미지에 엑셀 라이브러리가 없어서 xlsx(zip + xml)를 직접 연다.
    """
    def local(element):
        return element.tag.rsplit("}", 1)[-1]

    def text_of(element):
        # rPh는 발음 표기라 본문이 아니다.
        return "".join(t.text or "" for child in element if local(child) != "rPh"
                       for t in child.iter() if local(t) == "t")

    with zipfile.ZipFile(path) as book:
        shared = []
        if "xl/sharedStrings.xml" in book.namelist():
            shared = [text_of(si) for si in ElementTree.fromstring(book.read("xl/sharedStrings.xml"))]
        targets = {r.get("Id"): r.get("Target")
                   for r in ElementTree.fromstring(book.read("xl/_rels/workbook.xml.rels"))}
        sheet_path = None
        for element in ElementTree.fromstring(book.read("xl/workbook.xml")).iter():
            if local(element) == "sheet" and sheet_name in element.get("name"):
                rel_id = next(v for k, v in element.attrib.items() if k.endswith("}id"))
                target = targets[rel_id]
                sheet_path = target.lstrip("/") if target.startswith("/") else f"xl/{target}"
                break
        if sheet_path is None:
            raise SystemExit(f"'{sheet_name}' 시트를 찾지 못했습니다: {path}")

        rows = []
        for row in ElementTree.fromstring(book.read(sheet_path)).iter():
            if local(row) != "row":
                continue
            cells = {}
            for cell in row:
                column = re.match(r"[A-Z]+", cell.get("r")).group()
                kind = cell.get("t")
                value = next((c.text or "" for c in cell if local(c) == "v"), "")
                if kind == "s":
                    value = shared[int(value)]
                elif kind == "inlineStr":
                    value = "".join(t.text or "" for t in cell.iter() if local(t) == "t")
                cells[column] = value.strip()
            rows.append(cells)
        return rows


def load_questions(path):
    """질문이 적힌 행만 돌려준다. 열은 위치가 아니라 첫 행의 이름으로 찾는다."""
    if not Path(path).is_file():
        raise SystemExit(f"문항 파일이 없습니다: {path}")
    rows = read_sheet(path, QUESTIONS_SHEET)

    def column(prefix):
        for letter, name in (rows[0] if rows else {}).items():
            if name.startswith(prefix):
                return letter
        raise SystemExit(f"'{prefix}'로 시작하는 열이 없습니다. 첫 행의 열 이름을 확인하세요.")

    number, group, question = column("번호"), column("묶음"), column("질문")
    answers = [column("정답 문서 제목"), column("정답 문서가 또")]
    questions = []
    for row in rows[1:]:
        if row.get(question):
            names = [name.strip() for c in answers
                     for name in re.split(r"[\n;]", row.get(c, "")) if name.strip()]
            questions.append({"id": row.get(number, ""), "group": row.get(group, ""),
                              "question": row[question], "answers": names})
    return questions


def indexed_titles():
    """지금 색인에 든 문서의 {문서 번호: 제목}."""
    result = get_es_client().search(index=settings.ELASTICSEARCH_INDEX, body={
        "size": 0,
        "aggs": {"docs": {"terms": {"field": "doc_id", "size": 10000}, "aggs": {
            "one": {"top_hits": {"size": 1, "_source": ["title"]}}}}},
    })
    return {b["key"]: b["one"]["hits"]["hits"][0]["_source"]["title"]
            for b in result["aggregations"]["docs"]["buckets"]}


def resolve_answers(questions, titles):
    """
    정답 칸의 제목을 문서 번호로 바꾼다. 하나라도 못 찾은 문항은 채점에서 뺀다.
    일부 정답만으로 채점하면 점수가 조용히 틀리기 때문이다.
    """
    def key(text):
        return " ".join(text.split()).casefold()

    by_title = {}
    for doc_id, title in titles.items():
        by_title.setdefault(key(title), []).append(doc_id)

    ready, problems = [], []
    for item in questions:
        gold, reasons = set(), []
        for name in item["answers"]:
            found = [name] if name in titles else by_title.get(key(name), [])
            if len(found) == 1:
                gold.add(found[0])
            elif found:
                reasons.append(f"제목이 같은 문서가 {len(found)}개라 문서 번호로 적어야 함: {name}")
            else:
                reasons.append(f"색인에 없는 문서: {name}")
        if not item["answers"]:
            reasons.append("정답 문서가 비어 있음")
        if reasons:
            problems.append((item["id"], reasons))
        else:
            ready.append({**item, "gold": gold})
    return ready, problems


# ── 2. 검색 ──────────────────────────────────────────────────

def candidates(question, vector):
    """키워드 후보와 의미 후보를 가져온다. 챗봇의 search_hybrid와 같은 쿼리다."""
    size = settings.RETRIEVAL_CANDIDATE_SIZE

    def search(body):
        return get_es_client().search(index=settings.ELASTICSEARCH_INDEX, body={
            **body, "size": size, "_source": _SEARCH_SOURCE_FIELDS})["hits"]["hits"]

    bm25 = search({"query": {"bool": {"must": [{"multi_match": {
        "query": question, "fields": _BM25_FIELDS, "type": "best_fields"}}]}}})
    knn = search({"knn": {"field": "text_vector", "query_vector": vector,
                          "k": size, "num_candidates": max(size * 5, 50)}})
    return bm25, knn


def _minmax(hits):
    """0~1로 맞춘다. 전부 동점이면 1.0."""
    scores = [hit["_score"] for hit in hits]
    if not scores:
        return {}
    low, span = min(scores), max(scores) - min(scores)
    return {hit["_source"]["chunk_id"]: (hit["_score"] - low) / span if span else 1.0
            for hit in hits}


def rank_documents(method, bm25, knn):
    """후보 조각을 방식대로 점수 매겨, 중복 없는 문서 번호를 순위대로 돌려준다."""
    if method == "weighted_46":
        parts = [{c: s * weight for c, s in _minmax(hits).items()}
                 for hits, weight in ((bm25, WEIGHT_BM25), (knn, WEIGHT_KNN))]
    elif method == "rrf":
        parts = [_rrf_scores(bm25), _rrf_scores(knn)]
    else:
        raise ValueError(f"알 수 없는 검색 방식: {method}")

    chunks = {}
    for hit in bm25 + knn:
        chunks.setdefault(hit["_source"]["chunk_id"], hit["_source"])
    scored = [{"doc_id": source["doc_id"],
               "score": sum(part.get(chunk_id, 0.0) for part in parts)}
              for chunk_id, source in chunks.items()]
    scored.sort(key=lambda entry: entry["score"], reverse=True)
    return list(dict.fromkeys(entry["doc_id"] for entry in scored))


# ── 3. 채점 ──────────────────────────────────────────────────

def recall_at_k(ranked, gold):
    return len(gold & set(ranked[:TOP_K])) / len(gold)


def mrr_at_k(ranked, gold):
    return next((1 / rank for rank, doc_id in enumerate(ranked[:TOP_K], 1) if doc_id in gold), 0.0)


def evaluate(items, titles):
    vectors = embed_texts([item["question"] for item in items])
    rows = []
    for item, vector in zip(items, vectors):
        bm25, knn = candidates(item["question"], vector)
        for method in METHODS:
            ranked = rank_documents(method, bm25, knn)
            rows.append({
                "번호": item["id"], "묶음": item["group"], "질문": item["question"],
                "방식": method,
                "Recall@5": recall_at_k(ranked, item["gold"]),
                "MRR@5": mrr_at_k(ranked, item["gold"]),
                "정답 문서": " / ".join(titles[d] for d in sorted(item["gold"])),
                "찾은 문서 5개": " / ".join(titles.get(d, d) for d in ranked[:TOP_K]),
            })
    return rows


def summarize(rows):
    summary = []
    for method, label in METHODS.items():
        mine = [row for row in rows if row["방식"] == method]
        summary.append({
            "방식": method, "이름": label, "문항 수": len(mine),
            "Recall@5": sum(row["Recall@5"] for row in mine) / len(mine),
            "MRR@5": sum(row["MRR@5"] for row in mine) / len(mine),
            "다 못 찾은 문항": [row["번호"] for row in mine if row["Recall@5"] < 1],
        })
    return summary


def save(rows, summary, problems, out_dir):
    """실행할 때마다 새 파일로 남긴다. 이전 결과를 덮어쓰지 않는다."""
    now = datetime.now()
    base = out_dir / f"retrieval_{now:%Y%m%d_%H%M%S}"
    # utf-8-sig: 엑셀에서 바로 열어도 한글이 깨지지 않는다.
    with base.with_suffix(".csv").open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    base.with_suffix(".json").write_text(json.dumps({
        "measured_at": now.isoformat(timespec="seconds"),
        "conditions": {
            "index": settings.ELASTICSEARCH_INDEX, "top_k": TOP_K,
            "candidate_size": settings.RETRIEVAL_CANDIDATE_SIZE, "rrf_k": settings.RRF_K,
            "weights_bm25_knn": [WEIGHT_BM25, WEIGHT_KNN],
        },
        "summary": summary,
        "excluded": [{"번호": number, "이유": reasons} for number, reasons in problems],
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return base


def self_check():
    def hit(chunk_id, doc_id, score):
        return {"_score": score, "_source": {"chunk_id": chunk_id, "doc_id": doc_id}}

    bm25 = [hit("c1", "d1", 30.0), hit("c2", "d2", 20.0), hit("c4", "d4", 10.0)]
    knn = [hit("c3", "d3", 0.90), hit("c2", "d2", 0.85), hit("c1", "d1", 0.80)]
    # 양쪽에 다 나온 문서가 한쪽에만 나온 문서보다 위로 온다.
    assert rank_documents("rrf", bm25, knn) == ["d1", "d2", "d3", "d4"]
    # 의미 쪽 가중치가 커서 의미 1등(d3)이 키워드 1등(d1)을 앞선다.
    assert rank_documents("weighted_46", bm25, knn) == ["d3", "d2", "d1", "d4"]

    ranked = ["a", "b", "c", "d", "e", "f"]
    assert recall_at_k(ranked, {"b"}) == 1 and mrr_at_k(ranked, {"b"}) == 0.5
    assert recall_at_k(ranked, {"b", "f"}) == 0.5 and mrr_at_k(ranked, {"b", "f"}) == 0.5
    assert recall_at_k(ranked, {"f"}) == 0 and mrr_at_k(ranked, {"f"}) == 0

    titles = {"1": "연차 안내", "2": "회의록", "3": "회의록"}
    ready, problems = resolve_answers([
        {"id": "N1", "answers": ["연차  안내", "2"]}, {"id": "N2", "answers": ["회의록"]},
        {"id": "N3", "answers": ["없는 문서"]}, {"id": "N4", "answers": []}], titles)
    assert [(i["id"], i["gold"]) for i in ready] == [("N1", {"1", "2"})]
    assert [number for number, _ in problems] == ["N2", "N3", "N4"]
    print("계산식 확인 통과")


def main():
    parser = argparse.ArgumentParser(description="검색 방식별 Recall@5, MRR@5 채점")
    parser.add_argument("--questions", type=Path, default=QUESTIONS_FILE)
    parser.add_argument("--out", type=Path, default=OUT_DIR)
    parser.add_argument("--self-check", action="store_true", help="서버 없이 계산식만 확인")
    args = parser.parse_args()
    if args.self_check:
        return self_check()

    questions = load_questions(args.questions)
    if not questions:
        raise SystemExit(f"아직 적힌 질문이 없습니다. '{QUESTIONS_SHEET}' 시트에 질문과 정답 문서를 적어주세요.")
    titles = indexed_titles()
    items, problems = resolve_answers(questions, titles)

    print(f"색인 {settings.ELASTICSEARCH_INDEX} (문서 {len(titles)}개)")
    print(f"질문 {len(questions)}개 중 {len(items)}개 채점")
    for number, reasons in problems:
        print(f"  제외 {number}: {', '.join(reasons)}")
    if not items:
        raise SystemExit("채점할 수 있는 문항이 없습니다.")

    rows = evaluate(items, titles)
    summary = summarize(rows)
    print(f"\n{'Recall@5':>8}  {'MRR@5':>6}  방식")
    for entry in summary:
        print(f"{entry['Recall@5']:>8.3f}  {entry['MRR@5']:>6.3f}  {entry['이름']}")
        if entry["다 못 찾은 문항"]:
            print(f"{'':18}다 못 찾은 문항: {', '.join(entry['다 못 찾은 문항'])}")
    base = save(rows, summary, problems, args.out)
    print(f"\n저장: {base.name}.csv (문항별), {base.name}.json (요약과 조건)")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
