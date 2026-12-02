#!/usr/bin/env python3
"""Index source passages, validate graph annotations and run evidence-bearing queries."""
import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import unicodedata
from collections import defaultdict
from pathlib import Path

ID_KEYS = ("source_id", "paper_id", "document_id", "article_id", "sourceId", "paperId")
PASSAGE_KEYS = ("paragraph_id", "para_id", "passage_id", "jats_id", "pid", "paragraphId", "id")
TEXT_KEYS = ("text", "paragraph_text", "paragraph", "content", "passage", "body_text")
INSTANCE_TYPES = {
    "sample", "cohort", "dataset_instance", "model_instance", "material_instance",
    "experiment", "condition", "result", "finding",
}
COMPARISONS = {
    "outperforms": (r"outperform(?:s|ed|ing)?|surpass(?:es|ed|ing)?|beats?", r"outperformed|surpassed|beaten"),
    "better_than": (r"better\s+than|superior\s+to|outperform(?:s|ed|ing)?", r"outperformed"),
}
SENTENCE_BREAK = re.compile(r"[!?。！？;；]|\.(?=\s+[A-Z]|$)")
QUANTITY = re.compile(r"(?<![\w.])[-+−]?\d+(?:[,.]\d+)*(?:\s*(?:%|×|x\b))?")
RECORD_PREDICATES = {
    "reports", "uses", "defines", "measures", "evaluates_on", "compares",
    "has_condition", "has_result", "has_limitation",
}


def load(path):
    return json.loads(path.read_text(encoding="utf-8-sig"), parse_constant=lambda _: None)


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
                         encoding="utf-8")
    temporary.replace(path)


def first(mapping, keys):
    return next((str(mapping[key]).strip() for key in keys
                 if isinstance(mapping.get(key), (str, int)) and str(mapping[key]).strip()), "")


def norm(text):
    return " ".join(unicodedata.normalize("NFC", text).split())


def string(value):
    return isinstance(value, str) and bool(value.strip())


def records(value, label, issues):
    if not isinstance(value, list):
        issues.append(f"{label}: expected an array.")
        return
    for row in value:
        if isinstance(row, dict):
            yield row
        else:
            issues.append(f"{label}: skipped a non-object record.")


def mention(text, name):
    return re.search(r"(?<!\w)" + re.escape(norm(name)) + r"(?!\w)", norm(text), re.I)


def equivalent(left, right, hits, supporting, identity):
    """Require a literal alias definition or a shared citable persistent identifier."""
    a, b = left["name"], right["name"]
    if string(identity) and re.fullmatch(r"https?://[^\s]+|(?:DOI|ORCID|RRID):\S+", identity, re.I):
        return supporting <= {hit["source_id"] for hit in hits
                              if mention(hit["quote"], identity)
                              and (mention(hit["quote"], a) or mention(hit["quote"], b))}
    if norm(a).casefold() == norm(b).casefold():
        return False
    alias = rf"(?:{re.escape(norm(a))}\s*[（(]\s*{re.escape(norm(b))}|{re.escape(norm(b))}\s*[（(]\s*{re.escape(norm(a))})\s*[)）]"
    return supporting <= {hit["source_id"] for hit in hits
                          if re.search(r"(?<!\w)" + alias, norm(hit["quote"]), re.I)}


def sentences(hit, passages):
    text = unicodedata.normalize("NFC", passages[hit["source_id"], hit["paragraph_id"]]["text"])
    left, right = hit["start"], hit["end"]
    boundaries = list(SENTENCE_BREAK.finditer(text))
    start = max((match.end() for match in boundaries if match.end() <= left), default=0)
    stop = min((match.end() for match in boundaries if match.end() >= right), default=len(text))
    return [norm(part) for part in SENTENCE_BREAK.split(text[start:stop]) if part.strip()]


def compare_support(kind, subject, target, sentences, assertion):
    active, passive = COMPARISONS[kind]

    def names(node):
        return list(dict.fromkeys(name for label in [node["name"], *node.get("aliases", [])]
                                  for name in (label, re.sub(r"\s+(?:baseline|comparator)$", "", label, flags=re.I))
                                  if string(name)))

    support, reversed_claim = [], False
    for clause in sentences:
        for pattern, reverse_order in ((rf"\b(?:{passive})\s+by\b", True),
                                       (rf"\b(?:{active})\b(?!\s+by\b)", False)):
            for match in re.finditer(pattern, clause, re.I):
                before, after = clause[:match.start()], clause[match.end():]
                first, second = (target, subject) if reverse_order else (subject, target)
                has_first = any(mention(before, name) for name in names(first))
                has_second = any(mention(after, name) for name in names(second))
                opposite_first = any(mention(before, name) for name in names(second))
                opposite_second = any(mention(after, name) for name in names(first))
                negated = bool(re.search(r"\b(?:not|never|failed to)\s*$", before, re.I))
                if opposite_second and (opposite_first or not has_second):
                    reversed_claim = True
                if has_second and (has_first or not opposite_first) and negated == (assertion == "negated"):
                    support.append(clause)
    return support if not reversed_claim else []


def quantities(text):
    return {re.sub(r"[\s,]", "", token).lower().replace("×", "x").replace("−", "-")
            for token in QUANTITY.findall(text)}


def doi_key(text):
    return re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", text.strip(), flags=re.I).lower()


def public_metadata(record):
    return {k: record[k] for k in (
        "doi", "title", "authors", "license", "license_url", "url", "sha256", "source_sha256"
    ) if k in record}


def manifest_rows(value):
    if isinstance(value, list):
        for entry in value:
            yield from manifest_rows(entry)
    if isinstance(value, dict):
        if first(value, ID_KEYS + ("doi",)) or "title" in value:
            yield value
        else:
            for key, child in value.items():
                if isinstance(child, dict) and (first(child, ID_KEYS + ("doi",)) or "title" in child):
                    yield {"source_id": key, **child} if key not in (
                        "primary", "secondary", "metadata", "paper", "article",
                    ) else child
                else:
                    yield from manifest_rows(child)


def index_case(root):
    """Prefer per-paper JSON. Never apply aggregate-root metadata to mixed rows."""
    sources, passages, issues = {}, {}, []
    by_doi, file_owner, source_aliases = {}, {}, {}

    def register(sid, metadata):
        if sid not in sources:
            sources[sid] = {"source_id": sid}
        sources[sid].update({key: value for key, value in public_metadata(metadata).items()
                             if key not in sources[sid]})
        doi = first(metadata, ("doi",))
        if doi:
            by_doi.setdefault(doi_key(doi), sid)
        return sid

    for path in sorted(root.rglob("corpus-manifest.json")):
        try:
            for row in manifest_rows(load(path)):
                sid = first(row, ID_KEYS + ("id", "doi"))
                if not sid:
                    continue
                register(sid, row)
                for key in ("file", "filename", "path", "material_file", "json_file", "files"):
                    values = row.get(key, [])
                    if isinstance(values, str):
                        values = [values]
                    if isinstance(values, list):
                        for value in values:
                            if isinstance(value, str):
                                file_owner.setdefault(Path(value).name, sid)
        except (OSError, ValueError) as exc:
            issues.append(f"{path.name}: {exc}")

    def add(sid, pid, paragraph, locator, file, kind="paragraph"):
        key = (sid, pid)
        item = {"source_id": sid, "paragraph_id": pid, "text": paragraph,
                "locator": locator, "file": file, "locator_type": kind}
        if key not in passages:
            passages[key] = item
        elif norm(paragraph) != norm(passages[key]["text"]):
            issues.append(f"Differing text at {sid}/{pid} in {file}; retained "
                          f"{passages[key]['file']} for quote verification.")

    def resolve(record):
        explicit = first(record, ID_KEYS)
        doi = first(record, ("doi",))
        mapped = by_doi.get(doi_key(doi))
        if mapped:
            if explicit:
                source_aliases[explicit] = mapped
            return mapped
        return source_aliases.get(explicit, explicit) or doi_key(doi)

    def walk(value, inherited, section, file, aggregate=False, keyed_id=""):
        if isinstance(value, list):
            for child in value:
                walk(child, inherited, section, file, aggregate)
        elif isinstance(value, dict):
            metadata = value.get("metadata")
            current = {**metadata, **value} if isinstance(metadata, dict) else value
            own = resolve(current)
            if own:
                inherited = register(own, current)
            heading = first(value, ("section", "section_title", "heading")) or section
            pid = first(value, PASSAGE_KEYS) or keyed_id
            phrase = first(value, TEXT_KEYS)
            if pid and phrase:
                if inherited:
                    add(inherited, pid, phrase, heading, file)
                elif not aggregate or not any(
                    indexed["paragraph_id"] == pid and norm(indexed["text"]) == norm(phrase)
                    for indexed in passages.values()
                ):
                    issues.append(f"{file}/{pid}: missing unambiguous paper identity.")
            for key, child in value.items():
                if not isinstance(child, (dict, list)):
                    continue
                if key in ("authors", "metadata", "references", "citations", "output_contract"):
                    continue
                if key in ("paragraphs", "passages") and isinstance(child, dict):
                    for pkey, row in child.items():
                        if isinstance(row, str):
                            row = {"text": row}
                        walk(row, inherited, heading, file, aggregate, pkey)
                else:
                    walk(child, inherited, heading, file, aggregate)

    json_paths = sorted(root.rglob("*.json"),
                        key=lambda p: (p.name == "material.json", str(p)))
    for path in json_paths:
        if path.name in ("case.json", "corpus-manifest.json", "result.json", "output_contract.json"):
            continue
        file = path.relative_to(root).as_posix()
        try:
            data = load(path)
            aggregate = path.name == "material.json" and (
                len(sources) > 1 or any(p.name.startswith("secondary-") for p in json_paths)
                or (isinstance(data, dict) and any(k in data for k in ("papers", "documents", "articles")))
            )
            if aggregate and isinstance(data, dict):
                data = {k: v for k, v in data.items()
                        if k not in (*ID_KEYS, "doi", "title", "authors", "metadata")}
            walk(data, "" if aggregate else file_owner.get(path.name, ""), "", file, aggregate)
        except (OSError, ValueError) as exc:
            issues.append(f"{file}: {exc}")

    for path in sorted(p for p in root.rglob("*") if p.is_file()
                       and p.suffix.lower() in (".md", ".txt", ".pdf")
                       and p.name.lower() not in ("task.md", "readme.md", "instruction.md")):
        file = path.relative_to(root).as_posix()
        sid = file_owner.get(path.name)
        if sid and any(key[0] == sid for key in passages):
            continue
        if path.suffix.lower() != ".pdf" and passages and not sid:
            continue  # A Markdown rendition may duplicate an indexed paper.
        try:
            if path.suffix.lower() == ".pdf":
                if not shutil.which("pdftotext"):
                    issues.append(f"{file}: pdftotext unavailable.")
                    continue
                output = subprocess.run(["pdftotext", "-layout", str(path), "-"], check=True,
                                        capture_output=True, text=True, timeout=35)
                blocks = [(f"page-{n}", f"PDF page {n}", page, "pdf_page")
                          for n, page in enumerate(output.stdout.split("\f"), 1) if page.strip()]
            else:
                blocks = [(f"block-{n}", f"Text block {n}", block, "text_block")
                          for n, block in enumerate(re.split(r"\n\s*\n", path.read_text(
                              encoding="utf-8-sig")), 1) if block.strip()]
            if not blocks:
                issues.append(f"{file}: no readable text.")
                continue
            sid = register(sid or file, {})
            for pid, locator, text, kind in blocks:
                add(sid, pid, text.strip(), locator, file, kind)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            issues.append(f"{file}: {exc}")

    if not passages:
        issues.append("No citable passages indexed. Inspect the supplied files and adapt the index.")
    return {"sources": list(sources.values()), "passages": list(passages.values()),
            "issues": list(dict.fromkeys(issues))}


def derive(raw, index):
    sources = {row["source_id"]: row for row in index["sources"]}
    passages = {(row["source_id"], row["paragraph_id"]): row for row in index["passages"]}
    issues = []

    def evidence(items, label):
        found = {}
        for item in records(items, label, issues):
            sid = item.get("source_id")
            pid = str(item.get("paragraph_id", ""))
            passage = passages.get((sid, pid)) if string(sid) else None
            excerpt = item.get("quote")
            if not passage or not isinstance(excerpt, str) or not norm(excerpt):
                issues.append(f"{label}: missing evidence at {sid}/{pid}.")
                continue
            # Locate in original text while tolerating whitespace-only differences.
            tokens = re.split(r"\s+", unicodedata.normalize("NFC", excerpt).strip())
            text = unicodedata.normalize("NFC", passage["text"])
            matches = list(re.finditer(r"\s+".join(re.escape(token) for token in tokens), text))
            if not matches:
                issues.append(f"{label}: quotation absent at {sid}/{pid}.")
                continue
            start = item.get("start")
            match = next((m for m in matches if m.start() == start), None) if start is not None else matches[0]
            if match is None:
                issues.append(f"{label}: quotation offset did not match at {sid}/{pid}.")
                continue
            key = (sid, pid, match.start(), norm(match.group()))
            ev_id = "ev-" + hashlib.sha256(json.dumps(key, ensure_ascii=False).encode()).hexdigest()[:16]
            found[key] = {**item, "source_id": sid, "paragraph_id": pid, "evidence_id": ev_id,
                            "quote": match.group(), "start": match.start(), "end": match.end(), "file": passage["file"],
                            "locator": passage["locator"], "locator_type": passage["locator_type"]}
        return list(found.values())

    nodes, edges, aliases = {}, [], {}
    for row in records(raw.get("nodes", []), "nodes", issues):
        ref = row.get("id")
        if not string(ref) or ref in nodes or not string(row.get("type")) or not string(row.get("name")):
            issues.append(f"Invalid or duplicate node ID: {ref}.")
            continue
        hits = evidence(row.get("evidence", []), f"node {ref}")
        if not hits:
            continue
        item = {**row, "evidence": hits}
        names = row.get("aliases", [])
        if not isinstance(names, list) or not all(map(string, names)):
            issues.append(f"Node {ref}: ignored invalid aliases.")
            item.pop("aliases", None)
        paper_ids = {hit["source_id"] for hit in hits}
        if len(paper_ids) > 1 and (row.get("scope") != "concept" or row["type"] in INSTANCE_TYPES):
            issues.append(f"Node {ref}: cross-paper evidence requires an explicitly shared concept.")
            continue
        nodes[ref] = item
        aliases[ref] = ref

    alignments = []
    decisions = list(records(raw.get("alignments", []), "alignments", issues))
    separated = [(row["candidate"], row["target"]) for row in decisions
                 if row.get("decision") == "keep_separate"
                 and string(row.get("candidate")) and string(row.get("target"))]
    for decision in decisions:
        a, b = decision.get("candidate"), decision.get("target")
        action = decision.get("decision")
        hits = evidence(decision.get("evidence", []), f"alignment {a}/{b}")
        decision = {**decision, "evidence": hits}
        if (not string(a) or not string(b) or a not in aliases or b not in aliases or a == b
                or not string(decision.get("reason"))):
            issues.append(f"Invalid alignment: {a}/{b}.")
            continue
        a, b = aliases[a], aliases[b]
        if action == "merge":
            if a == b:
                continue
            left, right = nodes[a], nodes[b]
            supporting = {hit["source_id"] for hit in left["evidence"] + right["evidence"]}
            cited = {hit["source_id"] for hit in hits}
            conflicts = any({aliases.get(x), aliases.get(y)} == {a, b} for x, y in separated)
            if (conflicts or left["type"] != right["type"] or not supporting <= cited
                    or left.get("scope") != "concept" or right.get("scope") != "concept"
                    or left["type"] in INSTANCE_TYPES
                    or not equivalent(left, right, hits, supporting, decision.get("identity"))):
                issues.append(f"Unsupported or incompatible merge: {a}/{b}.")
                alignments.append({**decision, "decision": "unresolved"})
                continue
            names = [*right.get("aliases", []), left["name"], *left.get("aliases", [])]
            right["aliases"] = [name for name in dict.fromkeys(names) if name != right["name"]]
            cited_hits = {hit["evidence_id"]: hit for hit in [*right["evidence"], *left["evidence"]]}
            right["evidence"] = list(cited_hits.values())
            for ref in aliases:
                if aliases[ref] == a:
                    aliases[ref] = b
            del nodes[a]
        elif action not in ("keep_separate", "unresolved"):
            issues.append(f"Unknown alignment decision: {action}")
            continue
        alignments.append(decision)

    seen_edges = set()
    for row in records(raw.get("edges", []), "edges", issues):
        ref, a, b = row.get("id"), row.get("source"), row.get("target")
        kind = row.get("type")
        if (not all(map(string, (ref, a, b, kind))) or ref in seen_edges
                or a not in aliases or b not in aliases):
            issues.append(f"Edge {ref}: missing type, duplicate ID or unknown endpoint.")
            continue
        seen_edges.add(ref)
        if row.get("assertion") not in ("direct", "reported", "hypothesis", "negated"):
            issues.append(f"Edge {ref}: missing or invalid assertion.")
            continue
        hits = evidence(row.get("evidence", []), f"edge {ref}")
        if not hits:
            continue
        if len({hit["source_id"] for hit in hits}) != 1:
            issues.append(f"Edge {ref}: one claim edge must be scoped to one paper.")
            continue
        paper = hits[0]["source_id"]
        a, b = aliases[a], aliases[b]
        if a == b:
            issues.append(f"Edge {ref}: endpoints collapse to a self-link.")
            continue
        if any(paper not in {hit["source_id"] for hit in nodes[n]["evidence"]} for n in (a, b)):
            issues.append(f"Edge {ref}: at least one endpoint lacks evidence from {paper}.")
            continue
        spans = [(hit, sentences(hit, passages)) for hit in hits]
        clauses = list(dict.fromkeys(clause for _, parts in spans for clause in parts))
        if kind in COMPARISONS:
            clauses = compare_support(kind, nodes[a], nodes[b], clauses, row["assertion"])
            if not clauses:
                issues.append(f"Edge {ref}: comparison direction or comparator lacks support.")
                continue
            hits = [hit for hit, parts in spans if any(part in clauses for part in parts)]
        item = {**row, "source": a, "target": b, "source_id": paper, "evidence": hits}
        conditions = row.get("conditions")
        condition_hits = evidence(row.get("condition_evidence", []), f"edge {ref} condition")
        if "condition_evidence" in row:
            bound = [hit for hit in condition_hits if hit["source_id"] == paper
                     and any(norm(hit["quote"]) in clause for clause in clauses)
                     and any(hit["paragraph_id"] == claim["paragraph_id"] for claim in hits)]
            item["condition_evidence"] = bound
            if not bound or len(bound) != len(condition_hits):
                item.pop("conditions", None)
                issues.append(f"Edge {ref}: removed conditions outside the cited claim.")
        if isinstance(conditions, str):
            required = quantities(conditions)
            if required and not any(required <= quantities(clause) for clause in clauses):
                item.pop("conditions", None)
                issues.append(f"Edge {ref}: removed quantities without evidence in the same claim.")
        elif conditions is not None:
            item.pop("conditions")
            issues.append(f"Edge {ref}: conditions must be text.")
        if kind in COMPARISONS:
            item["claim_spans"] = clauses
        edges.append(item)

    return {"nodes": list(nodes.values()), "edges": edges, "alignments": alignments,
            "sources": list(sources.values()), "issues": list(dict.fromkeys(issues))}, aliases


def query(graph, aliases, spec):
    nodes = {node["id"]: node for node in graph["nodes"]}
    subject = spec.get("node")
    pivot = aliases.get(subject, subject)
    other = spec.get("other_node")
    other = aliases.get(other, other)
    direction = spec.get("direction", "either")
    if direction not in ("out", "in", "either"):
        raise ValueError(f"Unknown query direction {direction}")
    papers = set(spec.get("source_ids", []))
    types = set(spec.get("relations", []))
    assertions = set(spec.get("assertions", ["direct"]))
    edge_ids = set(spec.get("edge_ids", []))
    if spec.get("operation", "edges") == "alignments":
        decisions = [row for row in graph["alignments"]
                     if (not subject or subject in (row["candidate"], row["target"])
                         or pivot in (aliases.get(row["candidate"]), aliases.get(row["target"])))
                     and (not types or row["decision"] in types)
                     and papers <= {ev["source_id"] for ev in row["evidence"]}]
        ids = {aliases.get(row[key], row[key]) for row in decisions for key in ("candidate", "target")}
        return {"id": spec["id"], "question": spec["question"], "filters": spec,
                "status": "supported" if decisions else "undetermined",
                "subgraph": {"nodes": [node for key, node in nodes.items() if key in ids], "edges": []},
                "alignments": decisions,
                "evidence": list({ev["evidence_id"]: ev for row in decisions for ev in row["evidence"]}.values()),
                "boundary": "Only explicit alignment decisions are returned."}
    if spec.get("operation", "edges") != "edges":
        raise ValueError(f"Unknown query operation {spec['operation']}")
    if not (pivot or other or types or papers or edge_ids):
        raise ValueError("edge query needs a node, relation or source filter")
    matches = []
    for edge in graph["edges"]:
        if edge_ids and edge["id"] not in edge_ids:
            continue
        if types and edge["type"] not in types:
            continue
        if papers and edge["source_id"] not in papers:
            continue
        if edge["assertion"] not in assertions:
            continue
        endpoints = {"out": (edge["source"],), "in": (edge["target"],),
                     "either": (edge["source"], edge["target"])}
        if pivot and pivot not in endpoints[direction]:
            continue
        if other and (other not in endpoints["either"] or other == pivot):
            continue
        matches.append(edge)
    ids = {edge[key] for edge in matches for key in ("source", "target")}
    if pivot in nodes:
        ids.add(pivot)
    hit_papers = {edge["source_id"] for edge in matches}
    missing_edges = edge_ids - {edge["id"] for edge in matches}
    return {"id": spec["id"], "question": spec["question"], "filters": spec,
            "status": ("partial" if missing_edges else "supported") if matches else "undetermined",
            "subgraph": {"nodes": [node for key, node in nodes.items() if key in ids], "edges": matches},
            "evidence": list({ev["evidence_id"]: ev for edge in matches for ev in edge["evidence"]}.values()),
            "unresolved_source_ids": sorted(papers - hit_papers),
            "unresolved_edge_ids": sorted(missing_edges),
            "boundary": "An empty result means no verified graph edge matched these filters."}


def expected_questions(case):
    supplied = case.get("questions")
    expected = {}
    if isinstance(supplied, dict):
        for key, item in supplied.items():
            value = item.get("question") if isinstance(item, dict) else item
            if string(key) and string(value):
                expected[key] = value
    if isinstance(supplied, list):
        for item in supplied:
            if isinstance(item, dict):
                key, value = item.get("id") or item.get("question_id"), item.get("question")
                if string(key) and string(value):
                    expected[key] = value
    return expected


def expand_findings(raw, case, index, issues):
    """Turn question-tagged assertions into the regular evidence-checked draft."""
    if not any(field in raw for field in ("findings", "findings_by_question", "evidence_by_question")):
        return raw
    output = {**raw}
    for field in ("nodes", "edges", "queries"):
        output[field] = list(records(raw.get(field, []), field, issues))
    passages = {(row["source_id"], row["paragraph_id"]): row for row in index["passages"]}
    titles = {row["source_id"]: row.get("title") for row in index["sources"]}
    expected = expected_questions(case)
    known_edges = {row["id"] for row in output["edges"] if string(row.get("id"))}
    reserved_nodes = {row["id"] for row in output["nodes"] if string(row.get("id"))}
    entities, by_question = {}, defaultdict(list)

    def endpoint(value, finding, hit, role):
        attributes = value if isinstance(value, dict) else {"name": value}
        name = attributes.get("name")
        kind = attributes.get("type", "entity")
        scope = attributes.get("scope", "paper_instance")
        if not string(name) or not string(kind) or scope not in ("concept", "paper_instance"):
            raise ValueError(f"invalid {role} endpoint")
        key = attributes.get("key")
        if string(key):
            identity = ("explicit", key, norm(name).casefold())
        elif scope == "concept" and kind not in INSTANCE_TYPES:
            identity = ("concept", norm(name).casefold())
        else:
            identity = ("mention", finding, role)
        return (hit["source_id"], scope, kind, *identity), name

    findings = list(records(raw.get("findings", []), "findings", issues))
    grouped = raw.get("findings_by_question", {})
    if not isinstance(grouped, dict):
        issues.append("findings_by_question: expected an object.")
        grouped = {}
    for question, rows in grouped.items():
        if question not in expected:
            issues.append(f"findings_by_question: unknown question {question}.")
            continue
        for number, row in enumerate(records(rows, question, issues), 1):
            findings.append({**row, "question_ids": [question],
                             "require_mentions": True,
                             "id": row.get("id", f"{question}-finding-{number}")})
    selected = raw.get("evidence_by_question", {})
    if not isinstance(selected, dict):
        issues.append("evidence_by_question: expected an object.")
        selected = {}
    if selected and not (findings or output["edges"]):
        issues.append("Saved source evidence; detailed entities and relations still need review.")
    for question, rows in selected.items():
        if question not in expected:
            issues.append(f"evidence_by_question: unknown question {question}.")
            continue
        seen = set()
        for number, hit in enumerate(records(rows, question, issues), 1):
            sid, pid = hit.get("source_id"), hit.get("paragraph_id")
            paragraph = passages.get((sid, pid)) if string(sid) and string(pid) else None
            quote = hit.get("quote")
            if quote is None and paragraph:
                text = unicodedata.normalize("NFC", paragraph["text"])
                start, end = hit.get("start"), hit.get("end")
                if type(start) is int and type(end) is int and 0 <= start < end <= len(text):
                    window = text[start:end]
                    quote = window.strip()
                    hit = {**hit, "start": start + len(window) - len(window.lstrip())}
                elif start is None and end is None and len(text) <= 340:
                    quote = text
            offset = hit.get("start")
            if (not paragraph or not string(quote) or len(quote) > 600
                    or (offset is not None and (type(offset) is not int or offset < 0))):
                issues.append(f"Evidence {question}/{number}: missing original span or quote exceeds 600 characters.")
                continue
            key = (sid, pid, offset, norm(quote))
            if key in seen:
                continue
            seen.add(key)
            findings.append({
                "id": f"{question}-evidence-{number}", "source_id": sid, "paragraph_id": pid,
                "quote": quote, "start": hit.get("start"), "question_ids": [question],
                "subject": {"name": titles.get(sid) or sid, "type": "paper", "scope": "concept"},
                "predicate": "reports", "object": {"name": norm(quote), "type": "reported_statement"},
                "assertion": "reported",
            })
    for finding in findings:
        ref = finding.get("id")
        sid, pid = finding.get("source_id"), finding.get("paragraph_id")
        predicate = finding.get("predicate")
        if (not all(map(string, (ref, sid, pid, predicate))) or ref in known_edges):
            issues.append(f"Finding {ref}: invalid or duplicate ID, source, paragraph or predicate.")
            continue
        paragraph = passages.get((sid, pid))
        quote = finding.get("quote")
        if quote is None and paragraph and len(paragraph["text"]) <= 340:
            quote = paragraph["text"]
        if paragraph is None or not string(quote):
            issues.append(f"Finding {ref}: missing source text or short quotation.")
            continue
        hit = {"source_id": sid, "paragraph_id": pid, "quote": quote}
        if finding.get("start") is not None:
            hit["start"] = finding["start"]
        try:
            pair = [endpoint(finding.get(role), ref, hit, role) for role in ("subject", "object")]
        except ValueError as exc:
            issues.append(f"Finding {ref}: {exc}.")
            continue
        if finding.get("require_mentions"):
            subject, target = (name for _, name in pair)
            title = titles.get(sid)
            subject_present = mention(quote, subject) or (string(title) and mention(title, subject))
            relation_present = (predicate in RECORD_PREDICATES or predicate in COMPARISONS
                                or mention(quote, predicate.replace("_", " ")))
            if not (subject_present and mention(quote, target) and relation_present):
                issues.append(f"Finding {ref}: subject, object or predicate lacks a source anchor.")
                continue
        ids = []
        for key, name in pair:
            if key not in entities:
                node_id = "finding-node-" + hashlib.sha256(json.dumps(key).encode()).hexdigest()[:20]
                while node_id in reserved_nodes:
                    node_id += "-auto"
                reserved_nodes.add(node_id)
                item = {"id": node_id, "name": name, "scope": key[1], "type": key[2], "evidence": []}
                output["nodes"].append(item)
                entities[key] = item
            item = entities[key]
            item["evidence"].append(hit)
            ids.append(item["id"])
        output["edges"].append({
            **{k: finding[k] for k in ("conditions", "condition_evidence", "attribution", "metric")
               if k in finding},
            "id": ref, "source": ids[0], "target": ids[1], "type": predicate,
            "evidence": [hit], "assertion": finding.get("assertion", "direct"),
        })
        known_edges.add(ref)
        questions = finding.get("question_ids", [])
        if not isinstance(questions, list) or not all(map(string, questions)):
            issues.append(f"Finding {ref}: question_ids must be an array of strings.")
            continue
        for question in dict.fromkeys(questions):
            if question not in expected:
                issues.append(f"Finding {ref}: unknown question {question}.")
                continue
            by_question[question].append(ref)
    explicit = {spec["id"] for spec in output["queries"] if string(spec.get("id"))}
    for key, question in expected.items():
        if key in explicit:
            continue
        if not by_question[key]:
            issues.append(f"No cited finding for {key}.")
            continue
        output["queries"].append({"id": key, "question": question, "edge_ids": by_question[key],
                                  "assertions": ["direct", "reported", "hypothesis", "negated"]})
    return output


def execute_queries(raw, case, graph, aliases):
    issues = graph["issues"]
    expected = expected_questions(case)
    answers, ids, plans = [], set(), set()
    for spec in records(raw.get("queries", []), "queries", issues):
        spec = dict(spec)
        key = spec.get("id")
        try:
            if not string(key) or key in ids or (expected and key not in expected):
                raise ValueError("missing, duplicate or unexpected query ID")
            if key in expected:
                spec["question"] = expected[key]
            if not string(spec.get("question")):
                raise ValueError("missing query question")
            operation = spec.get("operation", "edges")
            direction = spec.get("direction", "either")
            nodes = []
            for field in ("node", "other_node"):
                ref = spec.get(field)
                if ref is not None and (not string(ref) or ref not in aliases):
                    raise ValueError(f"unknown {field}")
                nodes.append(aliases.get(ref))
            filters = []
            for field, default in (("relations", []), ("source_ids", []),
                                   ("assertions", ["direct"]), ("edge_ids", [])):
                values = spec.get(field, default)
                if not isinstance(values, list) or not all(map(string, values)):
                    raise ValueError(f"{field} must be an array of strings")
                filters.append(tuple(sorted(set(values))))
            plan = (operation, direction, *nodes, *filters) if operation == "edges" else (
                operation, nodes[0], *filters[:2])
            if plan in plans:
                raise ValueError("duplicate query plan")
            answer = query(graph, aliases, spec)
            if answer.get("unresolved_edge_ids"):
                issues.append(f"Query {key}: some cited findings could not be verified.")
            answers.append(answer)
            plans.add(plan)
            ids.add(key)
        except (TypeError, ValueError, KeyError) as exc:
            issues.append(f"Invalid query {key}: {exc}")
    if missing := expected.keys() - ids:
        issues.append("Missing executable queries: " + ", ".join(sorted(missing)))
    return answers


def contract_schema(contract):
    if isinstance(contract, list):
        return {key: {} for key in contract if isinstance(key, str)}, []
    if not isinstance(contract, dict):
        return {}, []
    if isinstance(contract.get("properties"), dict):
        return contract["properties"], contract.get("required", [])
    if isinstance(contract.get("fields"), list):
        return contract_schema(contract["fields"])
    if isinstance(contract.get("fields"), dict):
        return contract["fields"], []
    return {key: spec for key, spec in contract.items()
            if key not in ("required", "description", "type", "additionalProperties", "$schema")}, contract.get("required", [])


def compatible(value, kind):
    checks = {"string": str, "object": dict, "array": list, "boolean": bool,
              "integer": int, "number": (int, float), "null": type(None)}
    if kind not in checks:
        return True
    return isinstance(value, checks[kind]) and (kind not in ("number", "integer") or type(value) is not bool)


def validate_value(value, spec, path):
    if not isinstance(spec, dict):
        spec = {"type": spec}
    kind = spec.get("type")
    types = kind if isinstance(kind, list) else [kind] if isinstance(kind, str) else []
    if types and not any(isinstance(t, str) and compatible(value, t) for t in types):
        yield f"{path}: output_contract expects {' or '.join(map(str, types))}."
        return
    for option in ("anyOf", "oneOf"):
        variants = spec.get(option)
        if isinstance(variants, list):
            matches = sum(not list(validate_value(value, entry, path)) for entry in variants)
            if not matches or (option == "oneOf" and matches != 1):
                yield f"{path}: value does not satisfy {option}."
    if isinstance(spec.get("enum"), list) and value not in spec["enum"]:
        yield f"{path}: value is outside the output_contract enum."
    if "const" in spec and value != spec["const"]:
        yield f"{path}: value does not match the output_contract constant."
    if isinstance(value, dict):
        properties = spec.get("properties", {})
        for key in spec.get("required") or []:
            if key not in value:
                yield f"{path}.{key}: required field is missing."
        if isinstance(properties, dict):
            for key, child in properties.items():
                if key in value:
                    yield from validate_value(value[key], child, f"{path}.{key}")
    if isinstance(value, list) and isinstance(spec.get("items"), dict):
        for i, item in enumerate(value):
            yield from validate_value(item, spec["items"], f"{path}[{i}]")


def write_result(case, raw, graph, answers, out):
    if "case_id" not in case:
        raise ValueError("case.json has no case_id")
    source_ids = {source["source_id"] for source in graph["sources"]}
    edge_papers = {edge["source_id"] for edge in graph["edges"]}
    notes = list(dict.fromkeys(graph["issues"]))
    if len(answers) < 3:
        notes.append("Fewer than three unique, valid query plans were executed.")
    if not graph["nodes"] or not graph["edges"]:
        notes.append("No validated graph nodes or claim edges were available for part or all of the task.")
    if source_ids - edge_papers:
        notes.append("No validated edge for: " + ", ".join(sorted(source_ids - edge_papers)))
    status = raw.get("status")
    if not string(status):
        status = "partial" if notes else "success"
    def draft_list(key):
        value = raw.get(key, [])
        if isinstance(value, list):
            return value
        notes.append(f"{key}: expected an array.")
        return []

    uncertainty = draft_list("uncertainty")
    changes = [*draft_list("change_records"), *graph["alignments"]]
    result = {"case_id": case["case_id"], "status": status, "sources": graph["sources"],
              "uncertainty": uncertainty, "change_records": changes}
    pool = {"graph": {k: graph[k] for k in ("nodes", "edges", "alignments")},
            "knowledge_graph": {k: graph[k] for k in ("nodes", "edges", "alignments")},
            "nodes": graph["nodes"], "edges": graph["edges"], "relations": graph["edges"],
            "entities": graph["nodes"], "alignments": graph["alignments"],
            "query_results": answers, "queries": answers,
            "evidence": list({hit["evidence_id"]: hit for item in graph["nodes"] + graph["edges"]
                              for hit in item["evidence"]}.values()),
            "artifacts": ["graph.json", "queries.json"],
            "result": {"nodes": graph["nodes"], "edges": graph["edges"], "queries": answers}}
    fields, required = contract_schema(case.get("output_contract"))
    overrides = raw.get("contract_values", {})
    warnings = []
    if not isinstance(overrides, dict):
        overrides = {}
        warnings.append("contract_values: expected an object.")
    protected = {**result, **pool}
    warnings.extend(f"{key}: ignored override of a generated field."
                    for key in overrides if key in protected and overrides[key] != protected[key])
    for key in dict.fromkeys([*fields, *required]):
        if key not in result:
            if key in pool:
                result[key] = pool[key]
            elif key in overrides:
                result[key] = overrides[key]
            else:
                result[key] = None
                warnings.append(f"Populate {key} from the actual output_contract.")
        if key not in ("status", "uncertainty"):
            warnings.extend(validate_value(result[key], fields.get(key), key))
    if not any(k in result for k in ("graph", "knowledge_graph", "nodes", "entities", "result")):
        result["graph"] = pool["graph"]
    if not any(k in result for k in ("queries", "query_results", "result")):
        result["query_results"] = answers
    status_warnings = list(validate_value(result["status"], fields.get("status"), "status"))
    warnings.extend(status_warnings)
    if (notes or warnings) and result["status"] not in ("partial", "failed", "unavailable", "undetermined"):
        result["status"] = "partial"
    warnings.extend(message for message in validate_value(result["status"], fields.get("status"), "status")
                    if message not in status_warnings)
    result["uncertainty"] = [*uncertainty, *dict.fromkeys([*notes, *warnings])]
    uncertainty_warnings = list(validate_value(result["uncertainty"], fields.get("uncertainty"), "uncertainty"))
    warnings.extend(uncertainty_warnings)
    if warnings and result["status"] in ("success", "ok", "complete"):
        result["status"] = "partial"
    save(out / "result.json", result)
    save(out / "graph.json", graph)
    save(out / "queries.json", answers)
    return warnings


def inspect_index(index, source, contains, limit, max_chars):
    if not source and not contains:
        return {"sources": [{**row, "paragraphs": sum(
            item["source_id"] == row["source_id"] for item in index["passages"])}
            for row in index["sources"]], "issues": index["issues"][:10]}
    hits = []
    for row in index["passages"]:
        if source and row["source_id"] != source:
            continue
        original = unicodedata.normalize("NFC", row["text"])
        match = re.search(re.escape(contains), original, re.I) if contains else None
        if contains and match is None:
            continue
        start = max(0, match.start() - max_chars // 3) if match else 0
        end = min(len(original), start + max_chars)
        hits.append({**row, "text": original[start:end], "start": start, "end": end})
    return {"matches": len(hits), "passages": hits[:limit]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser("prepare", help="Create a citable passage index")
    prepare.add_argument("--input", type=Path, required=True)
    prepare.add_argument("--index", type=Path, required=True)
    inspect = commands.add_parser("inspect", help="List sources or inspect matching passages")
    inspect.add_argument("--index", type=Path, required=True)
    inspect.add_argument("--source")
    inspect.add_argument("--contains")
    inspect.add_argument("--limit", type=int, default=8, choices=range(1, 21), metavar="1–20")
    inspect.add_argument("--max-chars", type=int, default=800, choices=range(100, 2401), metavar="100–2400")
    build = commands.add_parser("build", help="Validate annotations, execute queries and export JSON")
    for flag in ("index", "draft", "case", "output"):
        build.add_argument(f"--{flag}", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "prepare":
        index = index_case(args.input)
        save(args.index, index)
        print(json.dumps({"passages": len(index["passages"]), "sources": list(
            (row["source_id"] for row in index["sources"])), "issues": index["issues"][:15]},
            ensure_ascii=False))
        return 0
    if args.command == "inspect":
        result = inspect_index(load(args.index), args.source, args.contains, args.limit, args.max_chars)
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    raw, index, case = load(args.draft), load(args.index), load(args.case)
    draft_issues = []
    if not isinstance(raw, dict):
        raw = {}
        draft_issues.append("Draft must be an object.")
    if not expected_questions(case) and isinstance(raw.get("question_texts"), dict):
        case = {**case, "questions": raw["question_texts"]}
    raw = expand_findings(raw, case, index, draft_issues)
    graph, aliases = derive(raw, index)
    graph["issues"] = list(dict.fromkeys([*index.get("issues", []), *draft_issues, *graph["issues"]]))
    answers = execute_queries(raw, case, graph, aliases)
    contract_warnings = write_result(case, raw, graph, answers, args.output)
    print(json.dumps({"nodes": len(graph["nodes"]), "edges": len(graph["edges"]),
                      "queries": len(answers), "issues": graph["issues"],
                      "contract_warnings": contract_warnings}, ensure_ascii=False))
    return int(bool(contract_warnings))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
        print(f"litgraph: {error}", file=sys.stderr)
        sys.exit(2)
