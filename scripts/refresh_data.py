#!/usr/bin/env python3
"""
Refresh de dados do dashboard "Governança de Produto — GRC Builder".

Busca dados frescos no Azure DevOps e substitui SOMENTE os blocos de dados
JSON embutidos no index.html (roadmap-data, flow-metrics-data,
timeline-cards-data) — o HTML/CSS/JS do dashboard NUNCA é tocado.

Uso:
    AZURE_DEVOPS_PAT=xxxxx python3 scripts/refresh_data.py

Requer a variável de ambiente AZURE_DEVOPS_PAT (Personal Access Token do
Azure DevOps com permissão de leitura em Work Items).
"""

import base64
import json
import os
import re
import statistics
import subprocess
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

ORG = "porttus"
PROJECT = "GRC Builder"
PROJECT_URL_ENC = "GRC%20Builder"

PAT = os.environ.get("AZURE_DEVOPS_PAT")
if not PAT:
    print("ERRO: variável de ambiente AZURE_DEVOPS_PAT não definida.")
    sys.exit(1)

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX_PATH = os.path.join(REPO_ROOT, "index.html")

RELEVANT_TREE_TYPES = "'Epic','Discovery','Feature','Solicitação','Melhoria','User Story','Bug','Spike','Incidente','Iniciativas'"
FLOW_TYPES_WIQL = "'Feature','Solicitação','Melhoria','User Story','Bug','Spike','Incidente','Iniciativas'"
RESOLVED = {"Closed", "Feito", "Removed"}
OPEN_STATES = {"New", "Backlog"}  # estados de "ainda não iniciado" — nem WIP, nem concluído
# Estados anteriores a "Análise Funcional" no fluxo — ainda não entraram em
# investigação/execução de verdade (New, Backlog, fila de refinamento).
# WIP "agora" conta a partir de Análise Funcional (inclusive) em diante.
PRE_ANALYSIS_STATES = {"New", "Backlog", "Aguardando Refinamento", "Em refinamento"}
FM_FLOW_TYPES = ["Melhoria", "User Story", "Bug", "Spike", "Incidente", "Iniciativas"]
FM_ALL_TYPES = ["Feature", "Solicitação", "Melhoria", "User Story", "Bug", "Spike", "Incidente", "Iniciativas"]
EXCLUDE_FE = {"Feature", "Solicitação", "Discovery"}
EXCLUDE_SCATTER = {"Feature", "Solicitação"}
DEV_EXCLUDE = {"Lucas Shihomatsu", "Amanda Ribeiro", "Thamerson Gomes",
               "Victor Resaghi", "Cesar Costa"}

WINDOW_START = datetime(2026, 1, 1, tzinfo=timezone.utc)
NOW = datetime.now(timezone.utc)
# Visão geral: recorte semestral (1º semestre = jan a jun, 2º = jul a dez), do início do semestre até hoje
SEM_START = datetime(NOW.year, 1 if NOW.month <= 6 else 7, 1, tzinfo=timezone.utc)
PREV_SEM_START = datetime(NOW.year if SEM_START.month == 7 else NOW.year - 1, 1 if SEM_START.month == 7 else 7, 1, tzinfo=timezone.utc)
SEM_NAME = ("2º" if SEM_START.month == 7 else "1º") + " semestre"
PREV_SEM_NAME = ("1º" if SEM_START.month == 7 else "2º") + " semestre"


def wiql(query):
    payload = json.dumps({"query": query})
    result = subprocess.run(
        ["curl", "-s", "-u", f":{PAT}", "-H", "Content-Type: application/json",
         "-d", payload, f"https://dev.azure.com/{ORG}/{PROJECT_URL_ENC}/_apis/wit/wiql?api-version=7.0"],
        capture_output=True, text=True,
    )
    return json.loads(result.stdout)


def batch_fetch(ids, fields):
    all_items = []
    for i in range(0, len(ids), 200):
        chunk = ids[i:i + 200]
        # errorPolicy=Omit: um item apagado ou sem permissao nao derruba o lote inteiro
        payload = json.dumps({"ids": chunk, "fields": fields, "errorPolicy": "Omit"})
        result = subprocess.run(
            ["curl", "-s", "-u", f":{PAT}", "-H", "Content-Type: application/json",
             "-d", payload,
             f"https://dev.azure.com/{ORG}/{PROJECT_URL_ENC}/_apis/wit/workitemsbatch?api-version=7.0"],
            capture_output=True, text=True,
        )
        data = json.loads(result.stdout)
        all_items.extend([x for x in data.get("value", []) if x])
        time.sleep(0.05)
    return all_items


def parse_dt(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


def in_window(iso):
    d = parse_dt(iso)
    return d is not None and WINDOW_START <= d <= NOW


def pctl(data, p):
    if not data:
        return None
    s = sorted(data)
    k = (len(s) - 1) * (p / 100)
    lo = int(k)
    hi = min(lo + 1, len(s) - 1)
    return round(s[lo] if lo == hi else s[lo] + (s[hi] - s[lo]) * (k - lo), 1)


def stats_block(vals):
    if not vals:
        return {"count": 0, "avg": None, "median": None, "p85": None, "min": None, "max": None}
    return {
        "count": len(vals), "avg": round(statistics.mean(vals), 1),
        "median": round(statistics.median(vals), 1), "p85": pctl(vals, 85),
        "min": round(min(vals), 1), "max": round(max(vals), 1),
    }


def iso_week_key(dt):
    y, w, _ = dt.isocalendar()
    return f"{y}-W{w:02d}"


def week_bounds(week_key):
    y, w = week_key.split("-W")
    y, w = int(y), int(w)
    jan4 = datetime(y, 1, 4, tzinfo=timezone.utc)
    week1_monday = jan4 - timedelta(days=jan4.isoweekday() - 1)
    monday = week1_monday + timedelta(weeks=w - 1)
    sunday = monday + timedelta(days=6, hours=23, minutes=59, seconds=59)
    return monday, sunday


def month_key(dt):
    return dt.strftime("%Y-%m")


def year_key(dt):
    return dt.strftime("%Y")


def month_end(mk):
    y, mo = int(mk[:4]), int(mk[5:7])
    ny, nmo = (y, mo + 1) if mo < 12 else (y + 1, 1)
    return datetime(ny, nmo, 1, tzinfo=timezone.utc) - timedelta(seconds=1)


def year_end(yk):
    y = int(yk)
    return datetime(y + 1, 1, 1, tzinfo=timezone.utc) - timedelta(seconds=1)


# =========================================================
#  PARTE 1 — Árvore de Roadmap (Épicos + Discovery)
# =========================================================
def build_roadmap_tree():
    print("Buscando árvore de roadmap (Épicos + Discovery)...")
    q = (f"SELECT [System.Id] FROM WorkItems WHERE [System.TeamProject] = @project "
         f"AND [System.WorkItemType] IN ({RELEVANT_TREE_TYPES})")
    ids = [wi["id"] for wi in wiql(q).get("workItems", [])]
    fields = ["System.Id", "System.Title", "System.WorkItemType", "System.State", "System.Parent"]
    items = batch_fetch(ids, fields)
    by_id_all = {it["fields"]["System.Id"]: it["fields"] for it in items}
    relevant_types = {"Epic", "Discovery", "Feature", "Solicitação", "Melhoria", "User Story", "Bug", "Spike", "Incidente", "Iniciativas"}

    def resolve_parent(id_):
        seen = set()
        cur = by_id_all.get(id_, {}).get("System.Parent")
        while cur is not None and cur not in seen:
            seen.add(cur)
            pf = by_id_all.get(cur)
            if pf is None:
                return None
            if pf.get("System.WorkItemType") in relevant_types:
                return cur
            cur = pf.get("System.Parent")
        return None

    nodes = {}
    for id_, f in by_id_all.items():
        t = f.get("System.WorkItemType")
        if t not in relevant_types:
            continue
        nodes[id_] = {"id": id_, "type": t, "title": f.get("System.Title", ""),
                      "state": f.get("System.State"), "true_parent": resolve_parent(id_)}

    children_of = defaultdict(list)
    for id_, n in nodes.items():
        if n["true_parent"] is not None:
            children_of[n["true_parent"]].append(id_)
    for p in children_of:
        children_of[p].sort(key=lambda cid: (nodes[cid]["state"] in RESOLVED, cid))

    def build_node(id_, level):
        n = nodes[id_]
        kids = [build_node(cid, level + 1) for cid in children_of.get(id_, [])]
        resolved = n["state"] in RESOLVED
        if kids:
            total = sum(k["total"] for k in kids)
            completed = sum(k["completed"] for k in kids)
        else:
            total, completed = 1, (1 if resolved else 0)
        pct = round(100 * completed / total) if total else 0
        return {"id": str(id_), "type": n["type"], "title": n["title"], "state": n["state"],
                "effective_state": n["state"], "level": level, "pct": pct, "total": total,
                "completed": completed, "resolved": resolved, "children": kids}

    def prune_display(node):
        kept = [prune_display(c) for c in node["children"] if not c["resolved"]]
        nn = dict(node)
        nn["children"] = kept
        return nn

    def count_nodes(node):
        return 1 + sum(count_nodes(c) for c in node["children"])

    epic_roots = sorted(i for i, n in nodes.items()
                         if n["type"] == "Epic" and n["true_parent"] is None and n["state"] not in RESOLVED)
    # Solicitações sem Épico pai são trabalho de ENTREGA (Delivery), não de
    # exploração — entram como raízes adicionais em Épicos, não em Discovery.
    orphan_solic = sorted(i for i, n in nodes.items() if n["type"] == "Solicitação" and n["true_parent"] is None)
    delivery_roots = epic_roots + orphan_solic
    epics_full = [build_node(r, 1) for r in delivery_roots]
    epics_display = [prune_display(r) for r in epics_full]
    e_total = sum(r["total"] for r in epics_full)
    e_completed = sum(r["completed"] for r in epics_full)
    epics_data = {
        "display": epics_display, "full": epics_full,
        "summary": {"total_items": e_total, "completed_items": e_completed,
                    "pct": round(100 * e_completed / e_total) if e_total else 0,
                    "n_roots": len(delivery_roots),
                    "visible_nodes": sum(count_nodes(r) for r in epics_display),
                    "full_nodes": sum(count_nodes(r) for r in epics_full),
                    "n_roots_active": sum(1 for r in epic_roots if nodes[r]["state"] == "Active")},
    }

    # Discovery: apenas itens do tipo Discovery em si — Solicitações órfãs
    # saíram daqui (ver acima) por serem trabalho de entrega, não exploração.
    disc_roots = sorted(i for i, n in nodes.items() if n["type"] == "Discovery" and n["true_parent"] is None)
    disc_full = [build_node(r, 1) for r in disc_roots]
    disc_display = [prune_display(r) for r in disc_full]
    d_total = sum(r["total"] for r in disc_full)
    d_completed = sum(r["completed"] for r in disc_full)
    discovery_data = {
        "display": disc_display, "full": disc_full,
        "summary": {"total_items": d_total, "completed_items": d_completed,
                    "pct": round(100 * d_completed / d_total) if d_total else 0,
                    "n_roots": len(disc_roots),
                    "visible_nodes": sum(count_nodes(r) for r in disc_display),
                    "full_nodes": sum(count_nodes(r) for r in disc_full)},
    }
    print(f"  Épicos: {epics_data['summary']}")
    print(f"  Discovery: {discovery_data['summary']}")
    return {"epics": epics_data, "discovery": discovery_data}, nodes, children_of


# =========================================================
#  PARTE 2 — Timeline (Feature/Solicitação/Discovery com datas)
# =========================================================
def fetch_iterations():
    print("Buscando sprints/iterations do time...")
    result = subprocess.run(
        ["curl", "-s", "-u", f":{PAT}",
         f"https://dev.azure.com/{ORG}/{PROJECT_URL_ENC}/_apis/work/teamsettings/iterations?api-version=7.0"],
        capture_output=True, text=True,
    )
    data = json.loads(result.stdout)
    # mapa: caminho completo da iteração (bate exatamente com System.IterationPath) -> {name, start, end}
    iter_map = {}
    for it in data.get("value", []):
        attrs = it.get("attributes", {})
        start = attrs.get("startDate")
        finish = attrs.get("finishDate")
        iter_map[it["path"]] = {
            "name": it["name"],
            "start": start[:10] if start else None,
            "end": finish[:10] if finish else None,
        }
    print(f"  {len(iter_map)} sprints encontrados.")
    return iter_map


def build_timeline_cards(roadmap_data, roadmap_nodes, children_of, iter_map, median_spike_cycle):
    print("Buscando datas (Start/Target) para cards da Timeline...")
    # Apenas Feature/Solicitação/Discovery alcançáveis a partir das árvores
    # ativas (epics.full + discovery.full) — não do universo total do projeto.
    tl_id_set = set()

    def collect(nodes):
        for n in nodes:
            if n["type"] in ("Feature", "Solicitação", "Discovery"):
                tl_id_set.add(int(n["id"]))
            collect(n.get("children", []))

    collect(roadmap_data["epics"]["full"])
    collect(roadmap_data["discovery"]["full"])
    tl_ids = sorted(tl_id_set)

    fields = ["System.Id", "Microsoft.VSTS.Scheduling.StartDate", "Microsoft.VSTS.Scheduling.TargetDate",
               "System.AssignedTo", "System.Tags", "System.IterationPath",
               "Microsoft.VSTS.Common.ActivatedDate", "Microsoft.VSTS.Common.ClosedDate", "System.CreatedDate"]
    items = batch_fetch(tl_ids, fields)
    sched = {it["fields"]["System.Id"]: it["fields"] for it in items}

    def count_all(id_):
        total, completed = 1, 0
        n = roadmap_nodes[id_]
        if n["state"] in RESOLVED:
            completed = 1
        kids = children_of.get(id_, [])
        if kids:
            total, completed = 0, 0
            for k in kids:
                kt, kc = count_all(k)
                total += kt
                completed += kc
        return total, completed

    cards = []
    for id_ in tl_ids:
        n = roadmap_nodes[id_]
        f = sched.get(id_, {})
        total, completed = count_all(id_)
        pct = round(100 * completed / total) if total else 0
        assignee = f.get("System.AssignedTo")
        start_date = f.get("Microsoft.VSTS.Scheduling.StartDate")
        target_date = f.get("Microsoft.VSTS.Scheduling.TargetDate")
        date_source = "real" if (start_date and target_date) else None
        # Problemas conhecidos de preenchimento errado no Azure DevOps:
        # - Itens com start > target têm datas invertidas no ADO.
        #   Para itens Feito/Closed com esse problema, preferimos o par
        #   ActivatedDate/ClosedDate que reflete o trabalho real.
        # - Itens Removed não devem aparecer no roadmap visual.
        if n["state"] == "Removed":
            continue  # pula — não renderizar no roadmap
        if start_date and target_date and target_date < start_date:
            # Datas invertidas no ADO: se houver ActivatedDate/ClosedDate, usa-os
            activated = f.get("Microsoft.VSTS.Common.ActivatedDate")
            closed    = f.get("Microsoft.VSTS.Common.ClosedDate")
            if activated and closed and closed >= activated:
                start_date  = activated
                target_date = closed
                date_source = "historico_real"
            else:
                # Inverte as datas do ADO para pelo menos ter algo coerente
                start_date, target_date = target_date, start_date
                date_source = "historico_real"

        # O Azure DevOps da Porttus limpa Start/Target Date quando o item é
        # fechado ("Feito"/"Closed"). Hierarquia de fallback por situação:
        #
        # RESOLVIDO sem datas:
        #   start  → ActivatedDate → CreatedDate
        #   target → ClosedDate (não usa ChangedDate: pode ser posterior ao encerramento)
        #
        # EM ABERTO sem ambas as datas:
        #   start  → ActivatedDate → CreatedDate
        #   target → estimativa via Previsibilidade usando o Cycle Time mediano
        #            (nunca usa ChangedDate como target pois é data de edição, não entrega)
        if not start_date or not target_date:
            activated = f.get("Microsoft.VSTS.Common.ActivatedDate")
            closed    = f.get("Microsoft.VSTS.Common.ClosedDate")
            created   = f.get("System.CreatedDate")

            if n["state"] in RESOLVED:
                start_date  = start_date  or activated or created
                target_date = target_date or closed    or activated or created
                date_source = date_source or "historico_real"
            else:
                # Em aberto: usa ActivatedDate como âncora de start real;
                # se não tiver, CreatedDate. Target via Previsibilidade.
                est_start = start_date or activated or created
                if est_start:
                    est_start_dt = parse_dt(est_start)
                    est_days = max(1, total) * median_spike_cycle
                    est_target_dt = est_start_dt + timedelta(days=round(est_days))
                    start_date  = start_date  or est_start
                    target_date = target_date or est_target_dt.isoformat()
                    date_source = date_source or "estimativa_previsibilidade"
        iteration_path = f.get("System.IterationPath")
        sprint = iter_map.get(iteration_path) if iteration_path else None
        raw_tags = f.get("System.Tags", "") or ""
        tags_list = [t.strip() for t in raw_tags.split(";") if t.strip()]
        cards.append({
            "id": str(id_), "type": n["type"], "title": n["title"], "state": n["state"],
            "pct": pct, "startDate": start_date[:10] if start_date else None,
            "targetDate": target_date[:10] if target_date else None,
            "assignee": assignee.get("displayName") if isinstance(assignee, dict) else None,
            "tags": tags_list, "sprint": sprint, "dateSource": date_source,
            "resolved": n["state"] in RESOLVED,
        })
    n_real = sum(1 for c in cards if c["dateSource"] == "real")
    n_hist = sum(1 for c in cards if c["dateSource"] == "historico_real")
    n_est = sum(1 for c in cards if c["dateSource"] == "estimativa_previsibilidade")
    n_none = sum(1 for c in cards if c["dateSource"] is None)
    print(f"  Timeline cards: {len(cards)} (datas reais: {n_real}, histórico real: {n_hist}, "
          f"estimadas via Previsibilidade: {n_est}, sem data: {n_none})")
    return cards


# =========================================================
#  PARTE 3 — Flow Metrics completo
# =========================================================
def build_flow_metrics():
    print("Buscando itens de fluxo (Feature/Solicitação/Melhoria/UserStory/Bug/Spike)...")
    q = (f"SELECT [System.Id] FROM WorkItems WHERE [System.TeamProject] = @project "
         f"AND [System.WorkItemType] IN ({FLOW_TYPES_WIQL})")
    ids = [wi["id"] for wi in wiql(q).get("workItems", [])]
    fields = ["System.Id", "System.WorkItemType", "System.State", "System.CreatedDate",
              "Microsoft.VSTS.Common.ActivatedDate", "Microsoft.VSTS.Common.ClosedDate",
              "System.ChangedDate", "System.Tags", "System.AssignedTo",
              "Microsoft.VSTS.Scheduling.StoryPoints"]
    items = batch_fetch(ids, fields)
    print(f"  Total de itens: {len(items)}")

    # Estados terminais que representam entrega real (Kanban: "Done" no fim do
    # fluxo) -- tipos diferentes usam rotulos diferentes para o mesmo conceito
    # (Closed é o padrao; Incidente e Iniciativas usam Feito historicamente).
    # "Removed" e tratado a parte: um item cancelado nunca atravessou o fluxo
    # ate a entrega, entao o Kanban nao conta esse item em Cycle Time, Lead
    # Time, Throughput nem WIP -- ele e excluido da populacao de fluxo inteira,
    # nao "resolvido".
    FLOW_DONE_STATES = {"Closed", "Feito"}

    records = []
    for it in items:
        f = it["fields"]
        t = f["System.WorkItemType"]
        state = f.get("System.State")
        if state == "Removed":
            continue  # trabalho cancelado -- fora da populacao de fluxo (Kanban)
        resolved = state in FLOW_DONE_STATES
        created = f.get("System.CreatedDate")
        activated = f.get("Microsoft.VSTS.Common.ActivatedDate")
        closed = f.get("Microsoft.VSTS.Common.ClosedDate")
        changed = f.get("System.ChangedDate")
        end_date = closed if resolved else None
        if resolved and not end_date:
            end_date = changed
        c_dt, a_dt, e_dt = parse_dt(created), parse_dt(activated), parse_dt(end_date)
        lead_days = (e_dt - c_dt).total_seconds() / 86400 if (c_dt and e_dt) else None
        cycle_days = (e_dt - a_dt).total_seconds() / 86400 if (a_dt and e_dt) else None
        assignee = f.get("System.AssignedTo")
        records.append({
            "id": f["System.Id"], "type": t, "state": state, "resolved": resolved,
            "created": created, "activated": activated, "end_date": end_date,
            "lead_days": lead_days, "cycle_days": cycle_days,
            "assignee": assignee.get("displayName") if isinstance(assignee, dict) else None,
            "tags": f.get("System.Tags", ""),
            "story_points": f.get("Microsoft.VSTS.Scheduling.StoryPoints"),
        })

    # ---- overall / by_type / flow_efficiency (período Jan/2026 - hoje) ----
    recs_period = [r for r in records if r["resolved"] and in_window(r["end_date"])]
    lead_all = [r["lead_days"] for r in recs_period if r["lead_days"] is not None]
    cycle_all = [r["cycle_days"] for r in recs_period if r["cycle_days"] is not None]
    overall = {"lead_time": stats_block(lead_all), "cycle_time": stats_block(cycle_all)}

    by_type = {}
    for t in FM_ALL_TYPES:
        lv = [r["lead_days"] for r in recs_period if r["type"] == t and r["lead_days"] is not None]
        cv = [r["cycle_days"] for r in recs_period if r["type"] == t and r["cycle_days"] is not None]
        if lv or cv:
            by_type[t] = {"lead_time": stats_block(lv), "cycle_time": stats_block(cv)}

    total_resolved_items = len(recs_period)
    relevant = [r for r in records if in_window(r.get("created")) or in_window(r.get("end_date")) or not r["resolved"]]
    total_items_considered = len(relevant)

    recs_fe = [r for r in recs_period if r["type"] not in EXCLUDE_FE]
    lead_fe = [r["lead_days"] for r in recs_fe if r["lead_days"] is not None]
    cycle_fe = [r["cycle_days"] for r in recs_fe if r["cycle_days"] is not None]
    lt_med, ct_med = statistics.median(lead_fe), statistics.median(cycle_fe)
    lt_p85, ct_p85 = pctl(lead_fe, 85), pctl(cycle_fe, 85)
    lt_avg, ct_avg = statistics.mean(lead_fe), statistics.mean(cycle_fe)
    flow_efficiency = {
        "median_pct": round(100 * ct_med / lt_med, 1), "p85_pct": round(100 * ct_p85 / lt_p85, 1),
        "avg_pct": round(100 * ct_avg / lt_avg, 1), "excluded_types": ["Feature", "Solicitação", "Discovery"],
        "n_lead": len(lead_fe), "n_cycle": len(cycle_fe),
    }

    # ---- semanas / meses / anos ----
    weeks = []
    cur = WINDOW_START
    while cur <= NOW:
        wk = iso_week_key(cur)
        if wk not in weeks:
            weeks.append(wk)
        cur += timedelta(days=7)
    last_wk = iso_week_key(NOW)
    if last_wk not in weeks:
        weeks.append(last_wk)
    weeks = sorted(set(weeks), key=lambda w: (int(w.split("-W")[0]), int(w.split("-W")[1])))
    week_end_map = {w: week_bounds(w)[1] for w in weeks}

    months = []
    y, m = 2026, 1
    while (y, m) <= (NOW.year, NOW.month):
        months.append(f"{y:04d}-{m:02d}")
        m += 1
        if m > 12:
            m = 1
            y += 1
    years = [str(yy) for yy in range(2026, NOW.year + 1)]

    def compute_bundle(period_keys, key_fn, end_fn):
        tbt = {p: {t: 0 for t in FM_FLOW_TYPES} for p in period_keys}
        cbt = {p: {t: 0 for t in FM_FLOW_TYPES} for p in period_keys}  # criados por tipo (inclui New)
        bc = {p: 0 for p in period_keys}
        bd = {p: 0 for p in period_keys}
        for r in records:
            if r["type"] == "Bug":
                if r["created"] and in_window(r["created"]):
                    pk = key_fn(parse_dt(r["created"]))
                    if pk in bc:
                        bc[pk] += 1
                if r["resolved"] and r["end_date"] and in_window(r["end_date"]):
                    pk = key_fn(parse_dt(r["end_date"]))
                    if pk in bd:
                        bd[pk] += 1
            # Throughput: conta itens que atingiram um estado terminal de
            # entrega (Closed ou Feito, conforme o fluxo de cada tipo) -- ja
            # exclui Removed porque esses itens nem entram em "records" (ver
            # filtro no carregamento). Kanban: throughput = itens que
            # concluiram o fluxo, e "concluir" nao depende do rotulo do
            # estado, e sim de ter chegado ao fim do fluxo daquele tipo.
            if r["resolved"] and r["end_date"] and in_window(r["end_date"]) and r["type"] in FM_FLOW_TYPES:
                pk = key_fn(parse_dt(r["end_date"]))
                if pk in tbt:
                    tbt[pk][r["type"]] += 1
            # Criados por tipo, no periodo de criacao -- conta TODOS os itens
            # (inclusive os que ainda estao em New hoje), para dar visao de
            # entrada/demanda, nao so de conclusao.
            if r["created"] and in_window(r["created"]) and r["type"] in FM_FLOW_TYPES:
                pk = key_fn(parse_dt(r["created"]))
                if pk in cbt:
                    cbt[pk][r["type"]] += 1

        def wip_at(dt_end):
            c = 0
            for r in records:
                if r["activated"]:
                    act_dt = parse_dt(r["activated"])
                    if act_dt <= dt_end:
                        end_dt = parse_dt(r["end_date"]) if r["end_date"] else None
                        if not r["resolved"] or (end_dt and end_dt > dt_end):
                            c += 1
            return c

        wip_series = [{"period": p, "wip": wip_at(min(end_fn(p), NOW))} for p in period_keys]
        return {"periods": period_keys, "throughput_by_type": tbt, "created_by_type": cbt, "bugs_created": bc,
                "bugs_delivered": bd, "wip_series": wip_series}

    print("  Calculando granularidade semanal...")
    gran_week = compute_bundle(weeks, iso_week_key, lambda p: week_end_map[p])
    print("  Calculando granularidade mensal...")
    gran_month = compute_bundle(months, month_key, month_end)
    print("  Calculando granularidade anual...")
    gran_year = compute_bundle(years, year_key, year_end)
    gran = {"week": gran_week, "month": gran_month, "year": gran_year}

    throughput_avg_per_week = round(
        sum(sum(v.values()) for v in gran_week["throughput_by_type"].values()) / len(weeks), 1)

    # ---- histograma / envelhecimento / bloqueios / dispersão ----
    recs_hist = [r for r in recs_period if r["type"] not in EXCLUDE_FE]
    cycle_vals = [r["cycle_days"] for r in recs_hist if r["cycle_days"] is not None]
    buckets = [(0, 3), (3, 7), (7, 14), (14, 21), (21, 35), (35, 60), (60, 999999)]
    labels = ["0-3d", "3-7d", "7-14d", "14-21d", "21-35d", "35-60d", "60d+"]
    histogram = [{"label": l, "count": sum(1 for v in cycle_vals if lo <= v < hi)}
                 for (lo, hi), l in zip(buckets, labels)]

    aging_items = []
    for r in records:
        if not r["resolved"] and r["state"] not in OPEN_STATES and r["type"] not in EXCLUDE_FE and r["type"] not in ("Incidente", "Iniciativas"):
            age_ref = r["activated"] or r["created"]  # fallback: nem todo item tem ActivatedDate preenchido
            age = (NOW - parse_dt(age_ref)).total_seconds() / 86400
            aging_items.append({"id": r["id"], "type": r["type"], "age_days": round(age, 1)})
    aging_items.sort(key=lambda x: -x["age_days"])
    age_buckets = [(0, 7), (7, 14), (14, 30), (30, 60), (60, 999999)]
    age_labels = ["0-7d", "7-14d", "14-30d", "30-60d", "60d+"]
    aging_hist = [{"label": l, "count": sum(1 for a in aging_items if lo <= a["age_days"] < hi)}
                  for (lo, hi), l in zip(age_buckets, age_labels)]

    blocked = [r for r in records if not r["resolved"] and "blocked" in (r.get("tags") or "").lower()]

    scatter = []
    for r in records:
        if r["resolved"] and r["cycle_days"] is not None and in_window(r["end_date"]) and r["type"] not in EXCLUDE_SCATTER:
            scatter.append({"date": r["end_date"][:10], "cycle_days": round(r["cycle_days"], 1),
                             "type": r["type"], "id": r["id"]})
    scatter.sort(key=lambda x: x["date"])

    # ---- títulos para aging/blocked ----
    need_ids = list({item["id"] for item in aging_items[:15]} | {b["id"] for b in blocked})
    titles = {}
    if need_ids:
        title_items = batch_fetch(need_ids, ["System.Id", "System.Title"])
        titles = {it["fields"]["System.Id"]: it["fields"]["System.Title"] for it in title_items}

    wip_aging_top = [{**item, "title": titles.get(item["id"], "")} for item in aging_items[:15]]
    blocked_items = [{"id": r["id"], "type": r["type"], "title": titles.get(r["id"], ""), "state": r["state"]}
                     for r in blocked]

    # ---- WIP atual ----
    # WIP "agora" (ao vivo): faixa explícita do fluxo — de "Análise Funcional"
    # até "Resolved" (inclusive nas duas pontas), incluindo Aguardando PR e
    # Fazendo. Fora dessa faixa: New, Backlog e fila de refinamento (ainda não
    # comprometido) de um lado; Closed/Feito (entrega) e Removed
    # (cancelamento) do outro.
    # WIP = todo trabalho em progresso a partir da etapa Backlog (definição da Governança de Produto):
    # entra qualquer estado depois de New; saem os concluídos (Closed, Feito, Resolved) e os cancelados (Removed).
    # Só itens de execução: Feature, Solicitação, Incidente e Iniciativas são agrupadores.
    WIP_EXCLUDED_STATES = {"New", "Closed", "Feito", "Resolved", "Removed"}
    WIP_TYPES = {"Melhoria", "User Story", "Bug", "Spike"}
    wip_now = [r for r in records if r["state"] not in WIP_EXCLUDED_STATES and r["type"] in WIP_TYPES]
    wip_now_by_type = dict(Counter(r["type"] for r in wip_now))
    wip_now_total = len(wip_now)

    # ---- capacity (Previsibilidade) ----
    cycle_avg = overall["cycle_time"]["avg"]
    capacity_per_day = round(wip_now_total / cycle_avg, 2) if cycle_avg else 0
    capacity_per_week = round(capacity_per_day * 7, 1)
    utilization_pct = round(100 * throughput_avg_per_week / capacity_per_week, 1) if capacity_per_week else 0
    capacity = {"wip_now": wip_now_total, "cycle_time_avg": cycle_avg, "capacity_per_day": capacity_per_day,
                "capacity_per_week": capacity_per_week, "actual_throughput_per_week": throughput_avg_per_week,
                "utilization_pct": utilization_pct}

    # ---- nota de lote de bugs (outlier) ----
    bugs_created_dates = defaultdict(list)
    for r in records:
        if r["type"] == "Bug" and r["created"] and in_window(r["created"]):
            d = parse_dt(r["created"])
            bugs_created_dates[iso_week_key(d)].append(d.date().isoformat())
    bugs_notes = {}
    for wk, dates in bugs_created_dates.items():
        if len(dates) < 10:
            continue
        top = Counter(dates).most_common(2)
        top_count = sum(c for _, c in top)
        if top_count / len(dates) > 0.6 and top_count >= 20:
            bugs_notes[wk] = (f"{top_count} dos {len(dates)} bugs criados nesta semana entraram em um lote de "
                              f"triagem concentrado em 1-2 dias, não reporte orgânico dia a dia.")

    # ---- por desenvolvedor (dedicação, entregas, produtividade, story points) ----
    def build_dev_periods(period_keys, key_fn):
        dev_stats = defaultdict(lambda: defaultdict(lambda: {"delivered": 0, "lead_sum": 0.0, "lead_n": 0,
                                                               "cycle_sum": 0.0, "cycle_n": 0}))
        for r in records:
            if r["type"] in EXCLUDE_FE or r["type"] not in FM_FLOW_TYPES:
                continue
            if not r["resolved"] or not r.get("assignee") or not r["end_date"]:
                continue
            if not in_window(r["end_date"]):
                continue
            pk = key_fn(parse_dt(r["end_date"]))
            if pk not in period_keys:
                continue
            s = dev_stats[r["assignee"]][pk]
            s["delivered"] += 1
            if r["lead_days"] is not None:
                s["lead_sum"] += r["lead_days"]
                s["lead_n"] += 1
            if r["cycle_days"] is not None:
                s["cycle_sum"] += r["cycle_days"]
                s["cycle_n"] += 1
        return dev_stats

    dedication = defaultdict(Counter)
    for r in records:
        if not r["resolved"] and r["state"] not in OPEN_STATES and r.get("assignee") and r["type"] in FM_FLOW_TYPES:
            dedication[r["assignee"]][r["type"]] += 1

    def finalize_dev(dev_stats, period_keys):
        devs = {}
        for dev in set(dev_stats.keys()) | set(dedication.keys()):
            period_data = {pk: dev_stats[dev].get(pk, {"delivered": 0, "lead_sum": 0.0, "lead_n": 0,
                                                        "cycle_sum": 0.0, "cycle_n": 0}) for pk in period_keys}
            wip_by_type = dict(dedication.get(dev, {}))
            devs[dev] = {"periods": period_data, "wip_by_type": wip_by_type,
                         "wip_total": sum(wip_by_type.values())}
        return devs

    gran_dev = {
        "week": {"periods": weeks, "developers": finalize_dev(build_dev_periods(weeks, iso_week_key), weeks)},
        "month": {"periods": months, "developers": finalize_dev(build_dev_periods(months, month_key), months)},
        "year": {"periods": years, "developers": finalize_dev(build_dev_periods(years, year_key), years)},
    }

    dev_delivery = defaultdict(Counter)
    for r in records:
        if r["type"] in EXCLUDE_FE or r["type"] not in FM_FLOW_TYPES:
            continue
        if r["resolved"] and r.get("assignee") and in_window(r["end_date"]):
            dev_delivery[r["assignee"]][r["type"]] += 1

    developers_list = []
    for dev in set(dedication.keys()) | set(dev_delivery.keys()):
        wip_by_type = dict(dedication.get(dev, {}))
        delivered_by_type = dict(dev_delivery.get(dev, {}))
        total_delivered = sum(delivered_by_type.values())
        developers_list.append({
            "name": dev, "wip_by_type": wip_by_type, "wip_total": sum(wip_by_type.values()),
            "delivered_by_type": delivered_by_type, "delivered_total": total_delivered,
            "avg_per_month": round(total_delivered / len(weeks), 1),
        })
    developers_list.sort(key=lambda d: -d["delivered_total"])
    developer_metrics = {"developers": developers_list, "months_count": len(weeks),
                         "period_label": "jan/2026 - hoje (semanal)"}

    dev_sp = defaultdict(lambda: {"total_sp": 0.0, "n": 0})
    for r in records:
        if r["type"] in EXCLUDE_FE or r["type"] not in FM_FLOW_TYPES:
            continue
        if r["resolved"] and r.get("assignee") and in_window(r["end_date"]) and r["story_points"] is not None:
            dev_sp[r["assignee"]]["total_sp"] += r["story_points"]
            dev_sp[r["assignee"]]["n"] += 1
    dev_story_points = {}
    for dev, d in dev_sp.items():
        avg = round(d["total_sp"] / d["n"], 1) if d["n"] else None
        dev_story_points[dev] = {"delivered_total_sp": round(d["total_sp"], 1), "delivered_items_with_sp": d["n"],
                                 "avg_sp_per_item": avg}

    flow_data = {
        "overall": overall, "by_type": by_type,
        "total_resolved_items": total_resolved_items, "total_items_considered": total_items_considered,
        "flow_efficiency": flow_efficiency, "throughput_avg_per_month": throughput_avg_per_week,
        "cycle_time_histogram": histogram, "wip_aging_histogram": aging_hist, "wip_aging_top": wip_aging_top,
        "blocked_items": blocked_items, "blocked_count": len(blocked_items),
        "wip_now_total": wip_now_total, "wip_now_by_type": wip_now_by_type, "bugs_notes": bugs_notes,
        "cycle_scatter": scatter, "capacity": capacity, "developer_metrics": developer_metrics,
        "dev_efficiency": gran_dev["week"], "dev_story_points": dev_story_points,
        "gran": gran, "gran_dev": gran_dev,
    }
    print(f"  Lead/Cycle Time recalculados. Flow Efficiency: {flow_efficiency['median_pct']}%")
    print(f"  Semanas: {weeks[0]} até {weeks[-1]} ({len(weeks)} semanas)")
    return flow_data


# =========================================================
#  PARTE 4 — Fila de Priorização (Backlog Priority / Stack Rank real)
# =========================================================
# =========================================================
#  PARTE 4b — Mapa de Demandas por Tipo (universo total do projeto)
# =========================================================
def build_predictability():
    """
    Previsibilidade real de entrega — substitui o antigo cálculo teórico de
    Capacity (Previsibilidade). Compara, para TODAS as Feature/Solicitação já
    concluídas no histórico do projeto, a TargetDate planejada original
    (quando o ADO ainda preservou o valor, ou seja, não foi zerado no
    fechamento) contra a ClosedDate real — a métrica mais honesta de "quando
    prometemos entregar" vs "quando de fato entregamos".
    """
    print("Calculando Previsibilidade real de entrega (Feature/Solicitação concluídas)...")
    q = ("SELECT [System.Id] FROM WorkItems WHERE [System.TeamProject] = @project "
         "AND [System.WorkItemType] IN ('Feature','Solicitação') "
         "AND [System.State] IN ('Closed','Feito')")
    ids = [wi["id"] for wi in wiql(q).get("workItems", [])]
    fields = ["System.Id", "Microsoft.VSTS.Scheduling.TargetDate", "Microsoft.VSTS.Common.ClosedDate"]
    items = batch_fetch(ids, fields)

    deltas, deltas_sem = [], []
    for it in items:
        f = it["fields"]
        target = f.get("Microsoft.VSTS.Scheduling.TargetDate")
        closed = f.get("Microsoft.VSTS.Common.ClosedDate")
        if not target or not closed:
            continue
        t = datetime.fromisoformat(target.replace("Z", "+00:00"))
        c = datetime.fromisoformat(closed.replace("Z", "+00:00"))
        deltas.append((c.date() - t.date()).days)
        if c >= SEM_START:
            deltas_sem.append((c.date() - t.date()).days)

    def summarize(ds):
        n = len(ds)
        if not n:
            return {"n_items": 0, "on_time_pct": None, "on_time_tol7_pct": None, "median_delay_days": None}
        return {"n_items": n,
                "on_time_pct": round(100 * sum(1 for d in ds if d <= 0) / n, 1),
                "on_time_tol7_pct": round(100 * sum(1 for d in ds if d <= 7) / n, 1),
                "median_delay_days": sorted(ds)[n // 2]}

    n = len(deltas)
    if n == 0:
        result = {"n_items": 0, "on_time_pct": None, "on_time_tol7_pct": None,
                   "late_pct": None, "avg_delay_days": None, "median_delay_days": None}
    else:
        on_time = sum(1 for d in deltas if d <= 0)
        on_time_tol7 = sum(1 for d in deltas if d <= 7)
        late = sum(1 for d in deltas if d > 0)
        avg_delay = round(sum(deltas) / n, 1)
        median_delay = sorted(deltas)[n // 2]
        result = {
            "n_items": n,
            "on_time_pct": round(100 * on_time / n, 1),
            "on_time_tol7_pct": round(100 * on_time_tol7 / n, 1),
            "late_pct": round(100 * late / n, 1),
            "avg_delay_days": avg_delay,
            "median_delay_days": median_delay,
        }
    result["semestre"] = summarize(deltas_sem)
    result["semestre"]["desde"] = SEM_START.strftime("%Y-%m-%d")
    print(f"  Previsibilidade: {result}")
    return result


def build_type_map():
    print("Buscando Mapa de Demandas por Tipo (jan/2026 em diante)...")
    TYPE_ORDER = ['Epic', 'Discovery', 'Feature', 'Solicitação', 'Melhoria', 'User Story', 'Bug', 'Spike', 'Incidente', 'Iniciativas']
    types_wiql = ",".join(f"'{t}'" for t in TYPE_ORDER)
    q = (f"SELECT [System.Id] FROM WorkItems WHERE [System.TeamProject] = @project "
         f"AND [System.WorkItemType] IN ({types_wiql}) "
         f"AND [System.CreatedDate] >= '2026-01-01'")
    ids = [wi["id"] for wi in wiql(q).get("workItems", [])]
    fields = ["System.Id", "System.WorkItemType", "System.State"]
    items = batch_fetch(ids, fields)

    counts = {t: {"total": 0, "open": 0, "done": 0} for t in TYPE_ORDER}
    for it in items:
        f = it["fields"]
        t = f["System.WorkItemType"]
        state = f["System.State"]
        if t not in counts:
            continue
        if state == "Removed":
            continue  # item cancelado/removido do board — nao entra na conta (nao e "aberto" nem "concluido")
        counts[t]["total"] += 1
        if state in {"Closed", "Feito", "Resolved"}:
            counts[t]["done"] += 1
        else:
            counts[t]["open"] += 1

    grand_total = sum(c["total"] for c in counts.values())
    type_map = []
    for t in TYPE_ORDER:
        c = counts[t]
        type_map.append({
            "type": t, "total": c["total"], "open": c["open"], "done": c["done"],
            "pct": round(100 * c["total"] / grand_total, 1) if grand_total else 0,
        })
    print(f"  Total mapeado: {grand_total} itens.")
    return {"items": type_map, "grand_total": grand_total}


# =========================================================
#  PARTE 4c — Composição por frente de trabalho
#  Regra: todo item aberto no fluxo, de "New" até "Resolved" (inclui
#  Backlog, refinamento, Aguardando PR e Fazendo), sem filtro de data.
#  Ficam fora apenas Closed/Feito (entregue) e Removed (cancelado).
#  Incidente entra na frente de Correção junto com Bug.
# =========================================================
def build_activity_composition():
    print("Buscando Composição por Frente de Trabalho (New até Resolved)...")
    COMP_TYPES = ['Melhoria', 'User Story', 'Bug', 'Spike']
    BUCKET = {'Melhoria': 'Melhoria', 'User Story': 'User Story', 'Bug': 'Bug',
              'Incidente': 'Bug', 'Spike': 'Spike'}
    types_wiql = ",".join(f"'{t}'" for t in FM_FLOW_TYPES)
    q = (f"SELECT [System.Id] FROM WorkItems WHERE [System.TeamProject] = @project "
         f"AND [System.WorkItemType] IN ({types_wiql}) "
         f"AND [System.State] NOT IN ('Closed','Feito','Removed')")
    ids = [wi["id"] for wi in wiql(q).get("workItems", [])]
    items = batch_fetch(ids, ["System.Id", "System.WorkItemType", "System.State"])

    counts = {t: 0 for t in COMP_TYPES}
    unmapped = Counter()
    for it in items:
        t = it["fields"]["System.WorkItemType"]
        b = BUCKET.get(t)
        if b: counts[b] += 1
        else: unmapped[t] += 1
    if unmapped:
        print(f"  AVISO: tipos no WIP sem frente na composição: {dict(unmapped)}")

    total = sum(counts.values())
    result = {t: {"count": counts[t], "pct": round(100 * counts[t] / total) if total else 0} for t in COMP_TYPES}
    print(f"  Total em andamento (New até Resolved): {total} — {result}")
    return {"items": result, "total": total, "period_label": "New até Resolved"}


# =========================================================
#  Onde foi o esforço do time (visão executiva)
#  Medida: dias em andamento (ActivatedDate até ClosedDate, ou até agora)
#  distribuídos por mês. Itens de execução: Melhoria, User Story, Bug, Spike.
#  Classificação pela iniciativa pai (sobe a hierarquia até achar uma):
#    Feature = Inovação · Solicitação = Evolução · Incidente/Iniciativas = Correção
#    Discovery e itens sem iniciativa ficam fora do mix
# =========================================================
MESES_PT = ["janeiro","fevereiro","março","abril","maio","junho","julho",
            "agosto","setembro","outubro","novembro","dezembro"]
EFFORT_CATS = ["Inovação", "Evolução", "Correção"]  # itens sem iniciativa ("Sem dono") ficam fora do mix
EFFORT_INIT = {"Feature": "Inovação", "Solicitação": "Evolução", "Incidente": "Correção",
               "Iniciativas": "Correção", "Discovery": "Discovery"}


def _month_starts(a, b):
    out, m = [], a.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    while m <= b:
        out.append(m)
        m = (m + timedelta(days=32)).replace(day=1)
    return out


def build_effort_mix():
    print(f"Calculando esforço por frente no {SEM_NAME} (dias em andamento, pela iniciativa pai)...")
    months = _month_starts(PREV_SEM_START, NOW)   # semestre anterior + semestre atual (para comparar)
    win_start = months[0]
    q = (f"SELECT [System.Id] FROM WorkItems WHERE [System.TeamProject] = @project "
         f"AND [System.WorkItemType] IN ('Melhoria','User Story','Bug','Spike') "
         f"AND [System.State] <> 'Removed' "
         f"AND ([System.State] NOT IN ('Closed','Feito','Resolved') "
         f"OR [Microsoft.VSTS.Common.ClosedDate] >= '{win_start.strftime('%Y-%m-%d')}')")
    ids = [wi["id"] for wi in wiql(q).get("workItems", [])]
    fields = ["System.Id", "System.WorkItemType", "System.State", "System.Parent", "System.Title",
              "Microsoft.VSTS.Common.ActivatedDate", "Microsoft.VSTS.Common.ClosedDate"]
    items = batch_fetch(ids, fields)
    allw = {it["id"]: it["fields"] for it in items}
    todo = {f.get("System.Parent") for f in allw.values()} - {None} - set(allw)
    while todo:
        got = batch_fetch(list(todo), fields)
        for g in got:
            allw[g["id"]] = g["fields"]
        todo = {g["fields"].get("System.Parent") for g in got} - {None} - set(allw)

    def classify(f):
        p, hops = f.get("System.Parent"), 0
        while p and p in allw and hops < 8:
            t = allw[p]["System.WorkItemType"]
            if t in EFFORT_INIT:
                return EFFORT_INIT[t], p
            p, hops = allw[p].get("System.Parent"), hops + 1
        return "Sem dono", None

    mkeys = [d.strftime("%Y-%m") for d in months]
    eff = {k: Counter() for k in mkeys}
    feat_eff = Counter()
    sem_keys = {d.strftime("%Y-%m") for d in months if d >= SEM_START}
    for it in items:
        f = it["fields"]
        a = parse_dt(f.get("Microsoft.VSTS.Common.ActivatedDate"))
        if not a:
            continue
        cat, init_id = classify(f)
        if cat == "Discovery":
            continue
        closed = f.get("System.State") in ("Closed", "Feito", "Resolved")
        e = parse_dt(f.get("Microsoft.VSTS.Common.ClosedDate")) if closed else NOW
        if not e or e <= a:
            continue
        t = max(a, win_start)
        while t < e:
            nxt = min(e, t + timedelta(days=1))
            k = t.strftime("%Y-%m")
            if k in eff:
                d = (nxt - t).total_seconds() / 86400
                eff[k][cat] += d
                if k in sem_keys and cat == "Inovação" and init_id:
                    feat_eff[init_id] += d
            t = nxt

    def pcts_of(keys):
        agg = Counter()
        for k in keys:
            agg.update(eff[k])
        tot = sum(agg[c] for c in EFFORT_CATS)
        return [round(100 * agg[c] / tot, 1) if tot else 0 for c in EFFORT_CATS]

    sem_months = [d for d in months if d >= SEM_START]
    tend = [[MESES_PT[d.month - 1][:3].capitalize() + ("*" if d.month == NOW.month and d.year == NOW.year else ""),
             pcts_of([d.strftime("%Y-%m")])] for d in sem_months]
    cur = pcts_of([d.strftime("%Y-%m") for d in sem_months])
    prev_keys = [d.strftime("%Y-%m") for d in months if d < SEM_START]
    prev = pcts_of(prev_keys) if prev_keys else None
    mes = f"{MESES_PT[sem_months[0].month - 1][:3]} a {MESES_PT[sem_months[-1].month - 1][:3]}"
    mes_prev = "no " + PREV_SEM_NAME

    def r(x):
        return int(round(x))

    def head_share(p, alvo):
        if 45 <= p <= 55: return f"Metade do esforço foi para {alvo}"
        if 30 <= p < 37: return f"Cerca de 1/3 do esforço foi para {alvo}"
        if 22 <= p < 28: return f"1/4 do esforço foi para {alvo}"
        return f"{r(p)}% do esforço foi para {alvo}"

    def vs(p, q):
        return f"Era {r(q)}% {mes_prev}" if q is not None else ""

    sub_inov = vs(cur[0], prev[0] if prev else None)
    if feat_eff:
        top_id, top_d = feat_eff.most_common(1)[0]
        tot_inov = sum(feat_eff.values())
        if tot_inov and top_d / tot_inov >= 0.4:
            titulo = allw[top_id]["System.Title"]
            titulo = titulo if len(titulo) <= 45 else titulo[:42] + "..."
            sub_inov += f". Puxada pela Feature #{top_id} ({titulo})"
    msgs = [
        ["Inovação", head_share(cur[0], "Features"), sub_inov, 0],
        ["Evolução", head_share(cur[1], "Solicitações"), vs(cur[1], prev[1] if prev else None), 1],
        ["Correção", f"{max(1, r(cur[2] / 10))} em cada 10 dias foram para correção", vs(cur[2], prev[2] if prev else None), 2],
    ]
    out = {
        "mes": mes,
        "periodo": f"no {SEM_NAME} ({mes}, até hoje)",
        "fonte": "dias em andamento · itens classificados pela iniciativa pai: Feature = Inovação, Solicitação = Evolução, Incidente = Correção",
        "atual": [[c, cur[i]] for i, c in enumerate(EFFORT_CATS)],
        "tend": tend,
        "msgs": msgs,
    }
    print(f"  {mes}: {dict(zip(EFFORT_CATS, cur))}")
    return out


# =========================================================
#  Correção por área do produto (últimos 3 meses fechados)
#  Itens de Correção = itens de execução cuja iniciativa pai é Incidente/Iniciativas.
#  Área = início do título (padrão "Área > Tela > Problema"), normalizada pelas regras abaixo.
#  Medida = dias em andamento no mês. Services = itens técnicos sem tela.
# =========================================================
import unicodedata as _ud

AREA_RULES = [
    ("firefighter", "Firefighter"),
    ("riscos", "Riscos e Controles"), ("rcm", "Riscos e Controles"),
    ("analise de risco", "Riscos e Controles"), ("painel de risco", "Riscos e Controles"),
    ("acessos", "Acessos"), ("acm", "Acessos"), ("identidade", "Acessos"),
    ("super usu", "Acessos"), ("criacao de usuario", "Acessos"),
    ("perfi", "Manutenção de Perfil"),
    ("workflow", "Workflows"), ("delegacao", "Workflows"),
    ("conector", "Conectores"), ("sync", "Conectores"), ("integracao", "Conectores"),
    ("login", "Login e Conta"), ("autentica", "Login e Conta"), ("conta", "Login e Conta"), ("senha", "Login e Conta"),
    ("auditoria", "Auditoria e Relatórios"), ("relat", "Auditoria e Relatórios"),
    ("administra", "Administração"), ("home", "Administração"),
    ("geral", "Services"), ("worker", "Services"), ("sistema", "Services"), ("api", "Services"),
    ("jobs", "Services"), ("core", "Services"), ("e-mail", "Services"), ("service", "Services"),
]


def _norm(s):
    return _ud.normalize("NFKD", s.lower()).encode("ascii", "ignore").decode()


def area_from_title(title):
    if "card de teste" in title.lower():
        return None
    head = _norm(title.split(">")[0] if ">" in title else title)
    for key, area in AREA_RULES:
        if key in head:
            return area
    return "Sem área"


def _fetch_exec_with_parents(win_start):
    q = (f"SELECT [System.Id] FROM WorkItems WHERE [System.TeamProject] = @project "
         f"AND [System.WorkItemType] IN ('Melhoria','User Story','Bug','Spike') "
         f"AND [System.State] <> 'Removed' "
         f"AND ([System.State] NOT IN ('Closed','Feito','Resolved') "
         f"OR [Microsoft.VSTS.Common.ClosedDate] >= '{win_start.strftime('%Y-%m-%d')}')")
    ids = [wi["id"] for wi in wiql(q).get("workItems", [])]
    fields = ["System.Id", "System.WorkItemType", "System.State", "System.Parent", "System.Title",
              "Microsoft.VSTS.Common.ActivatedDate", "Microsoft.VSTS.Common.ClosedDate"]
    items = batch_fetch(ids, fields)
    allw = {it["id"]: it["fields"] for it in items}
    todo = {f.get("System.Parent") for f in allw.values()} - {None} - set(allw)
    while todo:
        got = batch_fetch(list(todo), fields)
        for g in got:
            allw[g["id"]] = g["fields"]
        todo = {g["fields"].get("System.Parent") for g in got} - {None} - set(allw)
    return items, allw


def build_correction_by_area():
    print(f"Calculando Correção por área do produto ({SEM_NAME}, até hoje)...")
    months = _month_starts(SEM_START, NOW)
    bounds = [(d, min(NOW, (d + timedelta(days=32)).replace(day=1))) for d in months]
    items, allw = _fetch_exec_with_parents(months[0])

    def is_correction(f):
        p, hops = f.get("System.Parent"), 0
        while p and p in allw and hops < 8:
            t = allw[p]["System.WorkItemType"]
            if t in EFFORT_INIT:
                return EFFORT_INIT[t] == "Correção"
            p, hops = allw[p].get("System.Parent"), hops + 1
        return False

    eff = [Counter() for _ in months]
    ids_by_area = defaultdict(set)
    for it in items:
        f = it["fields"]
        if not is_correction(f):
            continue
        area = area_from_title(f.get("System.Title") or "")
        if not area:
            continue
        a = parse_dt(f.get("Microsoft.VSTS.Common.ActivatedDate"))
        if not a:
            continue
        closed = f.get("System.State") in ("Closed", "Feito", "Resolved")
        end = parse_dt(f.get("Microsoft.VSTS.Common.ClosedDate")) if closed else NOW
        if not end:
            continue
        for i, (s0, s1) in enumerate(bounds):
            s, e = max(a, s0), min(end, s1)
            if e > s:
                eff[i][area] += (e - s).total_seconds() / 86400
                ids_by_area[area].add(it["id"])
    total = Counter()
    for c in eff:
        total.update(c)
    tt = sum(total.values())
    mtot = [sum(c.values()) for c in eff]
    areas = []
    for area, v in total.most_common():
        areas.append({
            "area": area,
            "pct": round(100 * v / tt, 1) if tt else 0,
            "items": len(ids_by_area[area]),
            "monthly": [round(100 * eff[i][area] / mtot[i], 1) if mtot[i] else 0 for i in range(len(months))],
        })
    n_items = len(set().union(*ids_by_area.values())) if ids_by_area else 0
    n_sem = len(ids_by_area.get("Sem área", set()))
    out = {
        "months": [MESES_PT[d.month - 1][:3].capitalize() for d in months],
        "period": f"{MESES_PT[months[0].month - 1][:3]} a {MESES_PT[months[-1].month - 1][:3]}",
        "period_label": f"{SEM_NAME}, de {SEM_START.strftime('%d/%m')} até hoje",
        "areas": areas,
        "n_items": n_items,
        "identified_pct": round(100 * (n_items - n_sem) / n_items) if n_items else 0,
    }
    print(f"  {n_items} itens · top: {[(a['area'], a['pct']) for a in areas[:3]]}")
    return out


def build_flow_in_out(types=("Melhoria", "Bug")):
    """Entrada × saída mensal no semestre, por tipo (Bug e Melhoria), com o saldo do legado.
    Legado = itens criados antes do início do semestre e ainda abertos nessa data.
    Criados = abertos no semestre (CreatedDate) · Entregues = concluídos no semestre (Closed/Feito/Resolved).
    Saldo hoje = legado + criados - entregues = itens abertos agora. Cancelados (Removed) ficam fora."""
    print(f"Calculando criados × entregues no {SEM_NAME} (Bug e Melhoria, com legado)...")
    done = ("Closed", "Feito", "Resolved")
    months = _month_starts(SEM_START, NOW)
    start = SEM_START
    tw = ",".join(f"'{t}'" for t in types)
    q = (f"SELECT [System.Id] FROM WorkItems WHERE [System.TeamProject] = @project "
         f"AND [System.WorkItemType] IN ({tw}) "
         f"AND [System.State] <> 'Removed' "
         f"AND ([System.State] NOT IN ('Closed','Feito','Resolved') "
         f"OR [Microsoft.VSTS.Common.ClosedDate] >= '{start.strftime('%Y-%m-%d')}')")
    ids = [wi["id"] for wi in wiql(q).get("workItems", [])]
    items = batch_fetch(ids, ["System.Id", "System.WorkItemType", "System.State",
                              "System.CreatedDate", "Microsoft.VSTS.Common.ClosedDate"])
    mk = [m.strftime("%Y-%m") for m in months]
    out = {"labels": [MESES_PT[m.month - 1][:3].capitalize() + ("*" if m.month == NOW.month and m.year == NOW.year else "")
                      for m in months],
           "unit": "mês", "basis": "abertura", "since": start.strftime("%Y-%m-%d"), "sem": SEM_NAME, "types": []}
    for t in types:
        ent, sai = Counter(), Counter()
        legado = criados = entregues = entregues_legado = abertos_hoje = 0
        for it in items:
            f = it["fields"]
            if f.get("System.WorkItemType") != t:
                continue
            cr = parse_dt(f.get("System.CreatedDate"))
            c = parse_dt(f.get("Microsoft.VSTS.Common.ClosedDate"))
            is_done = f.get("System.State") in done
            if is_done and not c:
                continue
            old_item = cr and cr < start
            if old_item:
                legado += 1
            else:
                criados += 1
                ent[cr.strftime("%Y-%m")] += 1
            if is_done:
                entregues += 1
                entregues_legado += 1 if old_item else 0
                sai[c.strftime("%Y-%m")] += 1
            else:
                abertos_hoje += 1
        rows = [[ent[k], sai[k]] for k in mk]
        out["types"].append({"type": t, "weeks": rows, "in": criados, "out": entregues,
                             "legado": legado, "entregues_legado": entregues_legado,
                             "entregues_novos": entregues - entregues_legado, "saldo": abertos_hoje})
        assert legado + criados - entregues == abertos_hoje
        print(f"  {t}: legado {legado} · criados {criados} · entregues {entregues} "
              f"({entregues_legado} do legado) · saldo hoje {abertos_hoje}")
    return out


# =========================================================
#  Completude por frente (card do topo)
#  Itens de execução (Melhoria, User Story, Bug, Spike) cuja iniciativa pai
#  está ABERTA: Feature = Inovação, Solicitação = Evolução, Incidente = Correção.
#  Cancelados (Removed) ficam fora. Entregue = Closed, Feito ou Resolved.
# =========================================================
def build_completion_fronts():
    print("Calculando Completude por frente (Inovação, Evolução, Correção)...")
    types = "'Feature','Solicitação','Incidente','Iniciativas','Discovery','Epic','Melhoria','User Story','Bug','Spike'"
    q = (f"SELECT [System.Id] FROM WorkItems WHERE [System.TeamProject] = @project "
         f"AND [System.WorkItemType] IN ({types})")
    ids = [wi["id"] for wi in wiql(q).get("workItems", [])]
    allw = {it["id"]: it["fields"] for it in batch_fetch(ids, ["System.Id", "System.WorkItemType", "System.State", "System.Parent"])}
    closed_init = {"Closed", "Feito", "Removed", "Resolved"}
    done = {"Closed", "Feito", "Resolved"}
    fronts = {"Inovação": [0, 0], "Evolução": [0, 0], "Correção": [0, 0]}
    open_inits = {k: set() for k in fronts}
    wip_front = Counter()
    wip_excluded = {"New", "Closed", "Feito", "Resolved", "Removed"}
    for f in allw.values():
        if f["System.WorkItemType"] in ("Melhoria", "User Story", "Bug", "Spike") and f["System.State"] not in wip_excluded:
            p2, h2, fr2 = f.get("System.Parent"), 0, "Sem iniciativa"
            while p2 and p2 in allw and h2 < 8:
                t2 = allw[p2]["System.WorkItemType"]
                if t2 in EFFORT_INIT:
                    fr2 = EFFORT_INIT[t2]
                    break
                p2, h2 = allw[p2].get("System.Parent"), h2 + 1
            wip_front[fr2] += 1
        if f["System.WorkItemType"] not in ("Melhoria", "User Story", "Bug", "Spike"):
            continue
        if f["System.State"] in ("Removed", "Removido"):
            continue
        p, hops, front = f.get("System.Parent"), 0, None
        while p and p in allw and hops < 8:
            t = allw[p]["System.WorkItemType"]
            if t in EFFORT_INIT:
                front = EFFORT_INIT[t]
                break
            p, hops = allw[p].get("System.Parent"), hops + 1
        if front not in fronts or allw[p]["System.State"] in closed_init:
            continue
        fronts[front][0] += 1
        fronts[front][1] += f["System.State"] in done
        open_inits[front].add(p)
    total = sum(v[0] for v in fronts.values())
    delivered = sum(v[1] for v in fronts.values())
    out = {
        "total": total, "delivered": delivered,
        "pct": round(100 * delivered / total) if total else 0,
        "fronts": [{"front": k, "total": v[0], "delivered": v[1],
                    "pct": round(100 * v[1] / v[0]) if v[0] else 0,
                    "open_initiatives": len(open_inits[k])} for k, v in fronts.items()],
        "wip_by_front": dict(wip_front),
    }
    print(f"  Completude: {out['pct']}% ({delivered}/{total}) · " +
          " · ".join(f"{x['front']} {x['pct']}%" for x in out["fronts"]))
    return out


# =========================================================
#  Roadmap por horizonte (Agora · Próximo · Depois · Entregue)
#  Agora    = Feature/Solicitação em andamento (exceto o balde #7108)
#  Próximo  = Feature em New/A fazer, na ordem do backlog (StackRank)
#  Depois   = Discovery não concluída
#  Entregue = Feature/Solicitação concluída nos últimos 90 dias
#  Previsão (Agora): Monte Carlo sobre as entregas semanais da própria
#  iniciativa nas últimas 8 semanas, 85% de confiança.
# =========================================================
ROADMAP_BUCKETS = {7108}
# Roadmap por horizonte: lido da coluna do board "Iniciativas" do time Inovação
# (o board não mapeia a coluna Fazendo para um estado próprio; por isso vale a coluna, não o State)
INOVACAO_KANBAN_COL = "WEF_19E51B19EE7F4585B449006B3B8C70C5_Kanban.Column"
RMH_PROXIMO_COLS = ["New", "Aguardando Apresentação", "Em Apresentação", "Criando Demandas", "Pronta pra Downstream"]
RMH_AGORA_COLS = ["Fazendo"]


def build_roadmap_horizons(sim_runs=3000):
    import random
    print("Montando roadmap por horizonte (Agora, Próximo, Depois)...")
    rng = random.Random(42)
    types = "'Epic','Feature','Solicitação','Discovery','Incidente','Iniciativas','Melhoria','User Story','Bug','Spike'"
    q = (f"SELECT [System.Id] FROM WorkItems WHERE [System.TeamProject] = @project "
         f"AND [System.WorkItemType] IN ({types}) AND [System.State] <> 'Removed'")
    ids = [wi["id"] for wi in wiql(q).get("workItems", [])]
    fields = ["System.Id", "System.WorkItemType", "System.State", "System.Title", "System.Parent",
              "Microsoft.VSTS.Common.StackRank", "Microsoft.VSTS.Common.ClosedDate",
              "Microsoft.VSTS.Scheduling.TargetDate", "System.CreatedDate", "Microsoft.VSTS.Common.Priority",
              "System.AreaPath", INOVACAO_KANBAN_COL]
    allw = {it["id"]: it["fields"] for it in batch_fetch(ids, fields)}
    done_states = {"Closed", "Feito", "Resolved"}
    init_types = {"Feature", "Solicitação", "Discovery"}

    def epic_of(f):
        p, hops = f.get("System.Parent"), 0
        while p and p in allw and hops < 6:
            if allw[p]["System.WorkItemType"] == "Epic":
                return allw[p]["System.Title"]
            p, hops = allw[p].get("System.Parent"), hops + 1
        return None

    kids = defaultdict(list)
    for i, f in allw.items():
        if f["System.WorkItemType"] not in ("Melhoria", "User Story", "Bug", "Spike"):
            continue
        p, hops = f.get("System.Parent"), 0
        while p and p in allw and hops < 6:
            if allw[p]["System.WorkItemType"] in init_types:
                kids[p].append(i)
                break
            p, hops = allw[p].get("System.Parent"), hops + 1

    def progress_and_forecast(iid):
        ks = [allw[k] for k in kids.get(iid, [])]
        tot = len(ks)
        done = sum(1 for k in ks if k["System.State"] in done_states)
        rem = tot - done
        weekly = [0] * 8
        for k in ks:
            c = parse_dt(k.get("Microsoft.VSTS.Common.ClosedDate"))
            if c and k["System.State"] in done_states and NOW - timedelta(weeks=8) <= c < NOW:
                weekly[min(7, int((NOW - c).days // 7))] += 1
        res = {"done": done, "total": tot, "status": None, "p85": None}
        if tot == 0:
            res["status"] = "sem_itens"
        elif rem == 0:
            res["status"] = "pronta"
        elif sum(weekly) == 0:
            res["status"] = "parada"
        else:
            sims = []
            for _ in range(sim_runs):
                r, wk = rem, 0
                while r > 0 and wk < 104:
                    r -= rng.choice(weekly)
                    wk += 1
                sims.append(wk)
            sims.sort()
            res["status"] = "previsao"
            res["p85"] = (NOW + timedelta(weeks=sims[int(0.85 * len(sims))])).strftime("%Y-%m-%d")
        return res

    front = {"Feature": "Inovação", "Solicitação": "Evolução", "Discovery": "Discovery"}
    agora, proximo, depois, entregue = [], [], [], []
    for i, f in allw.items():
        t, st = f["System.WorkItemType"], f["System.State"]
        if t not in init_types or i in ROADMAP_BUCKETS:
            continue
        base = {"id": i, "type": t, "front": front[t], "title": f.get("System.Title", ""),
                "epic": epic_of(f), "state": st,
                "target": (f.get("Microsoft.VSTS.Scheduling.TargetDate") or "")[:10],
                "rank": f.get("Microsoft.VSTS.Common.StackRank"),
                "priority": f.get("Microsoft.VSTS.Common.Priority")}
        on_board = f.get("System.AreaPath") == "GRC Builder\\Inovação"
        col = f.get(INOVACAO_KANBAN_COL) or ""
        base["col"] = col
        if on_board and t == "Feature" and col in RMH_AGORA_COLS:
            base.update(progress_and_forecast(i))
            agora.append(base)
        elif on_board and t == "Feature" and col in RMH_PROXIMO_COLS:
            pf = progress_and_forecast(i)
            base.update({"done": pf["done"], "total": pf["total"]})
            proximo.append(base)
        elif on_board and t == "Discovery" and st not in done_states and col != "Feito":
            created = parse_dt(f.get("System.CreatedDate"))
            base["age_months"] = (NOW - created).days // 30 if created else None
            depois.append(base)
        elif t in ("Feature", "Solicitação") and st in done_states:
            c = parse_dt(f.get("Microsoft.VSTS.Common.ClosedDate"))
            if c and c >= NOW - timedelta(days=90):
                tg = parse_dt(f.get("Microsoft.VSTS.Scheduling.TargetDate"))
                base["closed"] = c.strftime("%Y-%m-%d")
                base["on_time"] = (c <= tg + timedelta(days=1)) if tg else None
                entregue.append(base)
    # Datas vencidas: só Target Date preenchida no Azure (nenhuma data é estimada aqui)
    vencidas = []
    status_by_id = {x["id"]: x for x in agora}
    for i, f in allw.items():
        t, st = f["System.WorkItemType"], f["System.State"]
        if t not in init_types or i in ROADMAP_BUCKETS or st in done_states:
            continue
        tg = parse_dt(f.get("Microsoft.VSTS.Scheduling.TargetDate"))
        if tg and tg < NOW:
            a = status_by_id.get(i, {})
            vencidas.append({"id": i, "type": t, "title": f.get("System.Title", ""), "state": st,
                             "target": tg.strftime("%Y-%m-%d"), "days_late": (NOW - tg).days,
                             "status": a.get("status"), "p85": a.get("p85")})
    vencidas.sort(key=lambda x: -x["days_late"])
    rank_key = lambda x: (x["rank"] is None, x["rank"] or 0)
    proximo.sort(key=rank_key)
    depois.sort(key=rank_key)
    agora.sort(key=rank_key)  # mesma ordem do board (Backlog Priority)
    entregue.sort(key=lambda x: x["closed"], reverse=True)
    out = {"agora": agora, "proximo": proximo, "depois": depois, "entregue": entregue, "vencidas": vencidas}
    print(f"  Agora {len(agora)} · Próximo {len(proximo)} · Depois {len(depois)} · Entregue (90d) {len(entregue)} · Datas vencidas {len(vencidas)}")
    return out


# =========================================================
#  Aba Métricas (dados brutos compactos; os cálculos por período e frente
#  são feitos no navegador, para os filtros funcionarem sem novo refresh)
#  Tempos sempre em P85. Frente pela iniciativa pai.
# =========================================================
# Níveis da Governança de Produto (atualizar em promoções/movimentações)
DEV_LEVELS = {
    "Henrique Guedes": "Especialista", "Guilherme Araujo": "Especialista",
    "Thiago Rego": "Arquiteto",
    "Rodrigo Lombardo Geribola": "Pleno", "Felipe Silva": "Pleno",
    "Júlia Maria Santos Barroso": "Júnior", "Myllena de Souza Bitar": "Júnior",
    "Henrique Romanini": "ABAP Júnior",
    "Jonathan Assunção": "Especialista",
}
# fora da visão por desenvolvedor e das referências do time nessa visão
DEV_METRICS_EXCLUDE = ["Amanda Ribeiro"]
# início no time: ritmo e tendência contam a partir desta data
DEV_START = {"Jonathan Assunção": "2026-10-20"}


def _ado_get(path):
    r = subprocess.run(["curl", "-s", "-u", f":{PAT}",
                        f"https://dev.azure.com/{ORG}/{PROJECT_URL_ENC}/_apis/wit/{path}"],
                       capture_output=True, text=True)
    try:
        return json.loads(r.stdout)
    except Exception:
        return {}


def _block_info(item_id):
    """Quando a tag blocked foi colocada, por quem, e o comentário feito naquele dia (motivo)."""
    import html as _html
    since, by = None, None
    for u in _ado_get(f"workitems/{item_id}/updates?api-version=7.1").get("value", []):
        fl = u.get("fields", {})
        if "System.Tags" in fl:
            new = (fl["System.Tags"].get("newValue") or "").lower()
            old = (fl["System.Tags"].get("oldValue") or "").lower()
            if "blocked" in new and "blocked" not in old:
                since = (fl.get("System.ChangedDate") or {}).get("newValue")
                by = (u.get("revisedBy") or {}).get("displayName")
    motivo = motivo_por = motivo_em = None
    if since:
        t0 = parse_dt(since)
        best = None
        for c in _ado_get(f"workItems/{item_id}/comments?api-version=7.1-preview.4").get("comments", []):
            txt = re.sub(r"\s+", " ", _html.unescape(re.sub("<[^>]+>", " ", c.get("text", "")))).strip()
            if not txt or txt.startswith(("Completing Pull Request", "Mentioned in")):
                continue
            d = parse_dt(c.get("createdDate"))
            gap = abs((d.date() - t0.date()).days)
            if gap <= 3 and (best is None or gap < best[0]):
                best = (gap, d, (c.get("createdBy") or {}).get("displayName"), txt)
        if best:
            txt = best[3]
            m = re.search(r"decis[aã]o:\s*(.*)", txt, re.I)
            if m:
                txt = m.group(1)
            motivo = txt[:170] + ("…" if len(txt) > 170 else "")
            motivo_por, motivo_em = best[2], best[1].strftime("%d/%m")
    return since, by, motivo, motivo_por, motivo_em


def build_metrics_v2():
    print("Montando dados da aba Métricas...")
    year_start = NOW.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
    q = (f"SELECT [System.Id] FROM WorkItems WHERE [System.TeamProject] = @project "
         f"AND [System.WorkItemType] IN ('Melhoria','User Story','Bug','Spike') AND [System.State] <> 'Removed' "
         f"AND ([System.State] NOT IN ('Closed','Feito','Resolved','New') "
         f"OR [Microsoft.VSTS.Common.ClosedDate] >= '{year_start.strftime('%Y-%m-%d')}')")
    ids = [wi["id"] for wi in wiql(q).get("workItems", [])]
    fields = ["System.Id", "System.WorkItemType", "System.State", "System.Parent", "System.Title",
              "System.CreatedDate", "Microsoft.VSTS.Common.ActivatedDate", "Microsoft.VSTS.Common.ClosedDate",
              "System.Tags", "System.AssignedTo", "Microsoft.VSTS.Scheduling.StoryPoints"]
    items = batch_fetch(ids, fields)
    allw = {it["id"]: it["fields"] for it in items}
    todo = {f.get("System.Parent") for f in allw.values()} - {None} - set(allw)
    while todo:
        got = batch_fetch(list(todo), ["System.Id", "System.WorkItemType", "System.Parent"])
        for g in got:
            allw[g["id"]] = g["fields"]
        todo = {g["fields"].get("System.Parent") for g in got} - {None} - set(allw)

    def front(f):
        p, hops = f.get("System.Parent"), 0
        while p and p in allw and hops < 8:
            t = allw[p]["System.WorkItemType"]
            if t in EFFORT_INIT:
                return EFFORT_INIT[t]
            p, hops = allw[p].get("System.Parent"), hops + 1
        return "Sem iniciativa"

    done = {"Closed", "Feito", "Resolved"}
    # histórico de estados das entregas do ano: etapa de desenvolvimento registrada, retornos do teste e quem desenvolveu
    import concurrent.futures as _cf
    closed_ids = [it["id"] for it in items if it["fields"]["System.State"] in done]
    def _hist(i):
        return i, _ado_get(f"workitems/{i}/updates?api-version=7.1").get("value", [])
    hist = {}
    with _cf.ThreadPoolExecutor(10) as ex:
        for i, v in ex.map(_hist, closed_ids):
            hist[i] = v
    DEV_ST = {"Em Desenvolvimento"}
    TEST_ST = {"Aguardando Teste", "Em teste", "Validação visual", "Resolved", "Aguardando PR"}
    BACK_ST = {"Aguardando Desenvolvimento", "Em Desenvolvimento"}
    def flow_info(i):
        ev, state, who = [], None, None
        for u in hist.get(i, []):
            fl = u.get("fields", {})
            d = (fl.get("System.ChangedDate") or {}).get("newValue")
            if not d:
                continue
            if "System.State" in fl:
                state = fl["System.State"].get("newValue")
            if "System.AssignedTo" in fl:
                a = fl["System.AssignedTo"].get("newValue")
                who = a.get("displayName") if isinstance(a, dict) else None
            ev.append((parse_dt(d), state, who))
        devtime, rework, seen_test, prev = Counter(), 0, False, None
        for j, (d, st_, w) in enumerate(ev):
            nxt = ev[j + 1][0] if j + 1 < len(ev) else d
            if st_ in DEV_ST:
                devtime[w] += (nxt - d).total_seconds() / 86400
            if st_ in TEST_ST:
                seen_test = True
            if seen_test and st_ in BACK_ST and prev in TEST_ST:
                rework += 1
            prev = st_ or prev
        skip = 0 if devtime else 1
        devwho = devtime.most_common(1)[0][0] if devtime else None
        return skip, rework, round(sum(devtime.values()), 1), devwho
    closed, wip, blocked = [], [], []
    for it in items:
        f = it["fields"]
        who = (f.get("System.AssignedTo") or {}).get("displayName") if isinstance(f.get("System.AssignedTo"), dict) else None
        cr = parse_dt(f.get("System.CreatedDate"))
        ac = parse_dt(f.get("Microsoft.VSTS.Common.ActivatedDate"))
        cl = parse_dt(f.get("Microsoft.VSTS.Common.ClosedDate"))
        fr = front(f)
        if f["System.State"] in done:
            if cl and ac and cl >= ac and cl >= year_start:
                skip, rework, devdays, devwho = flow_info(it["id"])
                # [frente, tipo, data, cycle, lead, responsável, pontos, pulou_dev, retornos_do_teste, dias_em_dev, quem_desenvolveu]
                closed.append([fr, f["System.WorkItemType"], cl.strftime("%Y-%m-%d"),
                               round((cl - ac).total_seconds() / 86400, 1), round((cl - cr).total_seconds() / 86400, 1),
                               who, f.get("Microsoft.VSTS.Scheduling.StoryPoints") or 0, skip, rework, devdays, devwho])
        else:
            ref = ac or cr
            is_blk = "blocked" in (f.get("System.Tags") or "").lower()
            wip.append([it["id"], f.get("System.Title", ""), f["System.WorkItemType"], f["System.State"], fr,
                        round((NOW - ref).total_seconds() / 86400, 1), 1 if is_blk else 0, who])
            if is_blk:
                since, by, motivo, mpor, mem = _block_info(it["id"])
                blocked.append({"id": it["id"], "title": f.get("System.Title", ""), "type": f["System.WorkItemType"],
                                "state": f["System.State"], "who": who or "Sem responsável",
                                "days": (NOW - parse_dt(since)).days if since else None, "by": by,
                                "motivo": motivo, "motivo_por": mpor, "motivo_em": mem})
    blocked.sort(key=lambda b: -(b["days"] or 0))
    out = {"generated": NOW.strftime("%Y-%m-%d"), "closed": closed, "wip": wip, "blocked": blocked,
           "levels": DEV_LEVELS, "exclude": DEV_METRICS_EXCLUDE, "start": DEV_START}
    print(f"  {len(closed)} entregas desde janeiro · WIP {len(wip)} · bloqueados {len(blocked)}")
    return out


# =========================================================
#  Visão Estratégica (portfólio): conclusão de cada iniciativa pelo fluxo no Azure
#  Discovery (até 20) + planejamento com histórias criadas (10) + execução pelo
#  estado de cada item no board, ponderada por story points (até 70).
#  Os demais campos da lista são editados na própria página.
# =========================================================
PORTFOLIO_DELIVERY = {6464: 8097}   # Discovery -> Feature de entrega confirmada
FLOW_WEIGHT = {"New": 0, "Backlog": .05, "Aguardando Refinamento": .1, "Em refinamento": .15,
               "Análise Funcional": .2, "Análise Técnica": .25, "Aguardando Desenvolvimento": .3,
               "Em Desenvolvimento": .5, "Aguardando PR": .65, "Aguardando Teste": .7, "Em teste": .8,
               "Validação visual": .9, "Resolved": .95, "Closed": 1, "Feito": 1, "Fazendo": .5,
               "Active": .5, "A fazer": .1, "Descoberta": .5, "Decisão": .8}


# ===== Regua de conclusao pelos boards da equipe Inovacao (definida pela Juliana em 01/12/2026) =====
# Iniciativas (Feature, Discovery, Solicitacao...): vale a coluna do board "Iniciativas".
# Quando a iniciativa ja tem tarefas (User Story, Bug, Melhoria, Spike) no board "Tarefas" da Inovacao,
# vale a MEDIA das tarefas, cada uma na sua coluna (entrar no board = 50%).
# O board de Delivery usa a MESMA logica (suas colunas equivalem por estado: Fazendo=Criando Demandas, Em teste, Resolved=Pronta para deploy...).
# Fora dos boards de Inovacao e Delivery (area Discovery, item excluido): 0%, com aviso; se tiver Feature de entrega vinculada, vale a dela.
INOVACAO_AREA = "GRC Builder\\Inovação"
DELIVERY_AREA = "GRC Builder\\Delivery"
INICIATIVA_TYPES = {"Discovery", "Feature", "Solicitação", "Incidente", "Iniciativas"}
TASK_TYPES = {"User Story", "Bug", "Melhoria", "Spike"}
BOARD_INICIATIVAS = {"new": 10, "aguardando apresentacao": 10, "em apresentacao": 20, "criando demandas": 30,
                     "pronta pra downstream": 40, "fazendo": 40, "feito": 100}
BOARD_TAREFAS = {"new": 50, "priorizada": 50, "em refinamento": 50, "em desenvolvimento": 50,
                 "validacao visual": 60, "aguardando pr": 70, "em teste": 80, "pronta para deploy": 90, "closed": 100}
# quando a tarefa nao traz a coluna do board, usa o estado (o board da Inovacao mapeia estados para colunas)
STATE_INICIATIVAS_DELIVERY = {"New": 10, "A fazer": 20, "Fazendo": 30, "Feito": 100}
STATE_TAREFAS = {"Validação visual": 60, "Aguardando Teste": 60, "Aguardando PR": 70, "Em teste": 80,
                 "Resolved": 90, "Closed": 100}


def _bnorm(s):
    s = _ud.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"\s+", " ", s).strip().lower()


def _in_area(area, base):
    area = area or ""
    return area == base or area.startswith(base + "\\")


def _in_inovacao(area):
    return _in_area(area, INOVACAO_AREA)


def _in_boards(area):
    return _in_area(area, INOVACAO_AREA) or _in_area(area, DELIVERY_AREA)


def _task_pct(f):
    col = f.get("System.BoardColumn")
    c = _bnorm(col)
    if c in BOARD_TAREFAS:
        return BOARD_TAREFAS[c], col
    st = f.get("System.State")
    return STATE_TAREFAS.get(st, 50), (st or "?")


def _bp(pct, board, col, n, detail):
    pct = int(pct)
    disc = min(pct, 40)
    return {"pct": pct, "board": board, "col": col, "n": n, "detail": detail,
            "parts": {"disc": disc, "plan": 0, "exec": pct - disc}}


def board_progress(i, t, desc, descendants):
    """Conclusao (0-100) de uma iniciativa pela regua dos boards de Inovacao."""
    typ = t.get("System.WorkItemType")
    area = t.get("System.AreaPath") or ""
    col = t.get("System.BoardColumn") or ""
    st = t.get("System.State")
    if not _in_boards(area):
        return _bp(0, "fora", None, 0, "fora dos boards de Inovação e Delivery (área " + (area.split("\\")[-1] or "?") + ")")
    if typ in TASK_TYPES:
        pct, lbl = _task_pct(t)
        return _bp(pct, "tarefas", lbl, 1, "Tarefas · " + str(lbl) + " = " + str(pct) + "%")
    if typ not in INICIATIVA_TYPES:
        return _bp(0, "fora", None, 0, "tipo " + str(typ) + " sem régua nos boards de Inovação e Delivery")
    if _bnorm(col) == "feito" or st in ("Feito", "Closed"):
        return _bp(100, "iniciativas", col or st, 0, "Iniciativas · Feito = 100%")
    tasks = [desc[x] for x in descendants(i)
             if desc[x].get("System.WorkItemType") in TASK_TYPES and desc[x].get("System.State") != "Removed"
             and _in_boards(desc[x].get("System.AreaPath"))]
    if tasks:
        vals = [_task_pct(f) for f in tasks]
        pct = int(sum(v for v, _ in vals) / len(vals) + 0.5)
        cnt = Counter((v, lbl) for v, lbl in vals)
        resumo = ", ".join(str(n) + " em " + str(lbl) for (v, lbl), n in sorted(cnt.items()))
        return _bp(pct, "tarefas", None, len(tasks),
                   "Tarefas · média de " + str(len(tasks)) + " tarefa" + ("s" if len(tasks) != 1 else "") + " (" + resumo + ") = " + str(pct) + "%")
    pct = STATE_INICIATIVAS_DELIVERY.get(st) if _in_area(area, DELIVERY_AREA) else BOARD_INICIATIVAS.get(_bnorm(col))
    if pct is None:
        return _bp(0, "iniciativas", col or None, 0, "Iniciativas · coluna \"" + (col or "?") + "\" sem regra = 0%")
    return _bp(pct, "iniciativas", col, 0, "Iniciativas · " + col + " = " + str(pct) + "%")


def board_progress_with_delivery(i, t, deliv, top, desc, descendants):
    """Como board_progress, mas um item fora dos boards (ex.: Discovery) usa a(s) Feature(s) de entrega vinculada(s)."""
    bp = board_progress(i, t, desc, descendants)
    if bp["board"] != "fora" or not deliv:
        return bp
    subs = [(d["id"], board_progress(d["id"], top[d["id"]], desc, descendants)) for d in deliv if d["id"] in top]
    subs = [(did, x) for did, x in subs if x["board"] != "fora"]
    if not subs:
        return bp
    pct = int(sum(x["pct"] for _, x in subs) / len(subs) + 0.5)
    ids = ", ".join("#" + str(did) for did, _ in subs)
    return _bp(pct, "entrega", None, sum(x["n"] for _, x in subs),
               "via entrega " + ids + " (" + ("Delivery" if _in_area(top[subs[0][0]].get("System.AreaPath"), DELIVERY_AREA) else "Inovação") + "): " + subs[0][1]["detail"])


def board_progress_missing():
    return {"pct": 0, "board": "fora", "col": None, "n": 0,
            "detail": "fora dos boards de Inovação e Delivery (item não encontrado no Azure DevOps: excluído ou sem acesso)",
            "parts": {"disc": 0, "plan": 0, "exec": 0}}


def build_strategy_azure(html, roadmap_horizons):
    seed = read_json_block(html, "strategy-portfolio-seed", {})
    ids = sorted({int(re.sub(r"\D", "", str(v.get("azureId") or k))) for k, v in seed.items()
                  if re.sub(r"\D", "", str(v.get("azureId") or k))})
    # também calcula para todas as Features, Solicitações e Discoveries do projeto,
    # para que um ID digitado na lista já tenha a conclusão na próxima atualização
    qi = ("SELECT [System.Id] FROM WorkItems WHERE [System.TeamProject] = @project "
          "AND [System.WorkItemType] IN ('Feature','Solicitação','Discovery') AND [System.State] <> 'Removed'")
    ids = sorted(set(ids) | {w["id"] for w in wiql(qi).get("workItems", [])})
    if not ids:
        return {"generated": NOW.strftime("%d/%m/%Y"), "items": {}}
    print(f"Calculando a conclusão de {len(ids)} demandas para a Visão Estratégica...")
    fields = ["System.Id", "System.WorkItemType", "System.State", "System.Parent", "System.Title",
              "Microsoft.VSTS.Scheduling.StoryPoints", "System.AreaPath", "System.BoardColumn"]
    roots = ids + list(PORTFOLIO_DELIVERY.values())
    top = {it["id"]: it["fields"] for it in batch_fetch(roots, fields)}
    desc, frontier = {}, roots[:]
    while frontier:
        q = ("SELECT [System.Id] FROM WorkItems WHERE [System.TeamProject] = @project "
             "AND [System.Parent] IN (" + ",".join(map(str, frontier)) + ")")
        ch = [w["id"] for w in wiql(q).get("workItems", []) if w["id"] not in desc]
        got = batch_fetch(ch, fields) if ch else []
        for g in got:
            desc[g["id"]] = g["fields"]
        frontier = [g["id"] for g in got]
    kids = defaultdict(list)
    for i, f in desc.items():
        kids[f.get("System.Parent")].append(i)

    def descendants(p):
        out, st = [], [p]
        while st:
            x = st.pop()
            for k in kids.get(x, []):
                out.append(k)
                st.append(k)
        return out

    def exec_frac(root):
        its = [desc[x] for x in descendants(root) if desc[x]["System.WorkItemType"] in ("User Story", "Bug", "Melhoria", "Spike")]
        if not its:
            return None, 0
        w = [(i.get("Microsoft.VSTS.Scheduling.StoryPoints") or 1) for i in its]
        return sum(a * FLOW_WEIGHT.get(i["System.State"], 0) for a, i in zip(w, its)) / sum(w), len(its)

    p85 = {x["id"]: x.get("p85") for x in roadmap_horizons.get("agora", [])}
    out = {}
    for i in ids:
        t = top.get(i)
        if not t:
            bp = board_progress_missing()
            out[str(i)] = {"progress": 0, "parts": bp["parts"], "board": "fora", "col": None, "n": 0, "detail": bp["detail"],
                           "base": {"discState": None, "type": None}, "disc": "Item não encontrado", "azTitle": "",
                           "note": "não encontrado no Azure DevOps (excluído ou sem acesso)", "deliv": [], "forecast": ""}
            continue
        typ, st = t["System.WorkItemType"], t["System.State"]
        deliv, forecast = [], ""   # sem previsão P85 na Visão Estratégica
        if typ == "Discovery":
            df = 1.0 if st in ("Closed", "Feito") else FLOW_WEIGHT.get(st, 0)
            sp = [desc[x] for x in descendants(i) if desc[x]["System.WorkItemType"] == "Spike"]
            if sp and df < 1:
                df = max(df, 0.8 * sum(FLOW_WEIGHT.get(s["System.State"], 0) for s in sp) / len(sp))
            root = PORTFOLIO_DELIVERY.get(i)
            ef, n = exec_frac(root) if root else (None, 0)
            if root and root in top:
                deliv = [{"id": root, "title": top[root]["System.Title"], "state": top[root]["System.State"]}]
            parts = {"disc": round(20 * df), "plan": 10 if n else 0, "exec": round(70 * (ef or 0))}
            note = "Discovery · " + st + (f" · entrega #{root} {top[root]['System.State']}" if deliv
                                          else (" · sem Feature de entrega vinculada" if st in ("Closed", "Feito") else ""))
        else:
            if st in ("Feito", "Closed", "Resolved"):
                parts, n = {"disc": 20, "plan": 10, "exec": 70}, 0
            else:
                ef, n = exec_frac(i)
                if ef is None and typ not in ("Feature", "Solicitação"):
                    ef, n = FLOW_WEIGHT.get(st, 0), 1
                parts = {"disc": 20, "plan": 10 if n else 0, "exec": round(70 * (ef or 0))}
            note = typ + " · " + st + (f" · {n} itens" if n and typ in ("Feature", "Solicitação")
                                       else (" · sem histórias criadas" if typ in ("Feature", "Solicitação") else ""))
        bp = board_progress_with_delivery(i, t, deliv, top, desc, descendants)
        out[str(i)] = {"progress": bp["pct"], "parts": bp["parts"], "board": bp["board"], "col": bp["col"], "n": bp["n"], "detail": bp["detail"],
                       "base": {"discState": st, "type": typ}, "disc": typ + " · " + st,
                       "azTitle": t.get("System.Title", ""), "note": note, "deliv": deliv, "forecast": forecast}
    print(f"  {len(out)} iniciativas com conclusão calculada (régua dos boards de Inovação)")
    return {"generated": NOW.strftime("%d/%m/%Y %H:%M"), "items": out}


def build_priority_queue():
    print("Buscando Fila de Priorização (itens Novo/A fazer, todos os tipos)...")
    QUEUE_TYPES = "'Discovery','Feature','Solicitação','Melhoria','User Story','Bug','Spike','Incidente','Iniciativas'"
    q = (f"SELECT [System.Id] FROM WorkItems WHERE [System.TeamProject] = @project "
         f"AND [System.WorkItemType] IN ({QUEUE_TYPES}) "
         f"AND [System.State] IN ('A fazer','New')")
    ids = [wi["id"] for wi in wiql(q).get("workItems", [])]
    fields = ["System.Id", "System.WorkItemType", "System.State", "System.Title",
              "Microsoft.VSTS.Common.StackRank", "Microsoft.VSTS.Common.Priority", "System.AssignedTo"]
    items = batch_fetch(ids, fields)

    def sort_key(it):
        rank = it["fields"].get("Microsoft.VSTS.Common.StackRank")
        has_rank = rank is not None
        return (not has_rank, rank if has_rank else it["fields"]["System.Id"])

    items.sort(key=sort_key)

    PRIO_LABEL = {1: "Crítica", 2: "Alta", 3: "Média", 4: "Baixa"}
    queue = []
    for pos, it in enumerate(items, start=1):
        f = it["fields"]
        assignee = f.get("System.AssignedTo")
        queue.append({
            "position": pos, "id": f["System.Id"], "type": f["System.WorkItemType"],
            "title": f["System.Title"], "state": f["System.State"],
            "priority": f.get("Microsoft.VSTS.Common.Priority"),
            "priorityLabel": PRIO_LABEL.get(f.get("Microsoft.VSTS.Common.Priority")),
            "assignee": assignee.get("displayName") if isinstance(assignee, dict) else None,
        })
    print(f"  Fila de Priorização: {len(queue)} itens.")
    return queue


# =========================================================
#  PARTE 5 — Injeção nos blocos JSON do index.html
# =========================================================
def replace_json_block(html, script_id, new_data):
    pattern = re.compile(rf'(<script id="{script_id}" type="application/json">)(.*?)(</script>)', re.DOTALL)
    m = pattern.search(html)
    if not m:
        print(f"  AVISO: bloco '{script_id}' não encontrado — pulando.")
        return html
    new_json = json.dumps(new_data, ensure_ascii=False)
    return html[:m.start()] + m.group(1) + new_json + m.group(3) + html[m.end():]


def read_json_block(html, block_id, default):
    m = re.search(r'<script id="' + re.escape(block_id) + r'" type="application/json">(.*?)</script>', html, re.S)
    if not m:
        return default
    try:
        return json.loads(m.group(1))
    except Exception:
        return default


def update_kpi_history(html, completion_fronts, flow_data, roadmap_horizons, predictability):
    """Guarda uma foto diária dos cards do topo para mostrar a variação em relação a ~30 dias atrás."""
    hist = read_json_block(html, "kpi-history-data", [])
    if not isinstance(hist, list):
        hist = []
    agora = roadmap_horizons.get("agora", [])
    today = {
        "date": NOW.strftime("%Y-%m-%d"),
        "completude": completion_fronts.get("pct"),
        "wip": flow_data.get("wip_now_total"),
        "bloqueados": flow_data.get("blocked_count"),
        "paradas": sum(1 for x in agora if x.get("status") in ("parada", "sem_itens")),
        "prazo": (predictability or {}).get("on_time_pct"),
        "prazo_sem": ((predictability or {}).get("semestre") or {}).get("on_time_pct"),
    }
    hist = [h for h in hist if h.get("date") != today["date"]] + [today]
    hist.sort(key=lambda h: h["date"])
    return hist[-400:]


def main():
    print(f"=== Refresh iniciado em {NOW.isoformat()} ===")
    if not os.path.exists(INDEX_PATH):
        print(f"ERRO: {INDEX_PATH} não encontrado.")
        sys.exit(1)

    html = open(INDEX_PATH, encoding="utf-8").read()

    roadmap_data, roadmap_nodes, children_of = build_roadmap_tree()
    iter_map = fetch_iterations()
    flow_data = build_flow_metrics()
    median_spike_cycle = None
    if flow_data["by_type"].get("Spike") and flow_data["by_type"]["Spike"]["cycle_time"]["median"] is not None:
        median_spike_cycle = flow_data["by_type"]["Spike"]["cycle_time"]["median"]
    elif flow_data["overall"]["cycle_time"]["median"] is not None:
        median_spike_cycle = flow_data["overall"]["cycle_time"]["median"]
    else:
        median_spike_cycle = 4.2  # fallback histórico conhecido
    timeline_cards = build_timeline_cards(roadmap_data, roadmap_nodes, children_of, iter_map, median_spike_cycle)
    priority_queue = build_priority_queue()
    type_map = build_type_map()
    activity_composition = build_activity_composition()
    effort_mix = build_effort_mix()
    correction_by_area = build_correction_by_area()
    flow_in_out = build_flow_in_out()
    completion_fronts = build_completion_fronts()
    roadmap_horizons = build_roadmap_horizons()
    metrics_v2 = build_metrics_v2()
    predictability = build_predictability()

    html = replace_json_block(html, "roadmap-data", roadmap_data)
    html = replace_json_block(html, "timeline-cards-data", timeline_cards)
    html = replace_json_block(html, "flow-metrics-data", flow_data)
    html = replace_json_block(html, "priority-queue-data", priority_queue)
    html = replace_json_block(html, "type-map-data", type_map)
    html = replace_json_block(html, "activity-composition-data", activity_composition)
    html = replace_json_block(html, "effort-mix-data", effort_mix)
    html = replace_json_block(html, "correction-area-data", correction_by_area)
    html = replace_json_block(html, "flow-in-out-data", flow_in_out)
    html = replace_json_block(html, "completion-fronts-data", completion_fronts)
    html = replace_json_block(html, "roadmap-horizons-data", roadmap_horizons)
    html = replace_json_block(html, "metrics-v2-data", metrics_v2)
    html = replace_json_block(html, "strategy-azure-data", build_strategy_azure(html, roadmap_horizons))
    html = replace_json_block(html, "refresh-meta-data", {"generated_at": NOW.isoformat()})
    html = replace_json_block(html, "predictability-data", predictability)
    html = replace_json_block(html, "kpi-history-data",
                              update_kpi_history(html, completion_fronts, flow_data, roadmap_horizons, predictability))

    with open(INDEX_PATH, "w", encoding="utf-8") as fh:
        fh.write(html)

    print("=== Refresh concluído com sucesso. index.html atualizado. ===")
    print("Visão Estratégica: conclusão das iniciativas recalculada pelo Azure DevOps; os demais campos são editados na própria aba.")


if __name__ == "__main__":
    main()
