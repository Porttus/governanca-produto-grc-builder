"""Testes da regua de conclusao pelos boards de Inovacao e do batch_fetch tolerante a item apagado.
Rodar: python3 scripts/test_board_progress.py"""
import json, os, sys, unittest
from unittest import mock
os.environ.setdefault("AZURE_DEVOPS_PAT", "teste")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import refresh_data as R

INO = "GRC Builder\\Inovação"
def item(typ, col=None, state="New", area=INO, parent=None):
    return {"System.WorkItemType": typ, "System.BoardColumn": col, "System.State": state, "System.AreaPath": area, "System.Parent": parent}
def calc(root, kids=()):
    desc = {100 + k: f for k, f in enumerate(kids)}
    for f in desc.values(): f["System.Parent"] = 1
    return R.board_progress(1, root, desc, lambda p: list(desc) if p == 1 else [])

class Regua(unittest.TestCase):
    def test_board_iniciativas(self):
        esperado = {"New": 10, "Aguardando Apresentação": 10, "Em Apresentação": 20, "Criando Demandas": 30, "Pronta pra Downstream": 40, "Feito": 100}
        for col, pct in esperado.items():
            r = calc(item("Feature", col))
            self.assertEqual((r["pct"], r["board"]), (pct, "iniciativas"), col)
        self.assertEqual(calc(item("Feature", "EM APRESENTACAO"))["pct"], 20)          # sem acento e em maiuscula
        self.assertEqual(calc(item("Discovery", "Criando Demandas", "Descoberta"))["pct"], 30)
    def test_board_tarefas_na_raiz(self):
        esperado = {"New": 50, "Priorizada": 50, "Em refinamento": 50, "Em desenvolvimento": 50, "Validação visual": 60, "Aguardando PR": 70, "Em teste": 80, "Pronta para deploy": 90, "Closed": 100}
        for col, pct in esperado.items():
            self.assertEqual(calc(item("User Story", col))["pct"], pct, col)
    def test_media_das_tarefas(self):
        r = calc(item("Feature", "Criando Demandas"), [item("User Story", "New"), item("Bug", "Em teste"), item("Melhoria", "Closed")])
        self.assertEqual((r["pct"], r["board"], r["n"]), (77, "tarefas", 3))              # (50+80+100)/3 = 76,67 -> 77
        self.assertIn("média de 3 tarefas", r["detail"])
        r = calc(item("Feature", "Fazendo"), [item("User Story", "New")] * 3)
        self.assertEqual(r["pct"], 50)                                                      # entrou no board de tarefas = 50%
        self.assertEqual(calc(item("Feature", "Fazendo"), [item("Spike", "Validação visual"), item("Spike", "Aguardando PR")])["pct"], 65)
    def test_tarefa_removida_e_de_outra_area_nao_contam(self):
        r = calc(item("Feature", "Criando Demandas"), [item("User Story", "Closed"), item("User Story", "New", "Removed"), item("User Story", "New", area="GRC Builder\\Discovery")])
        self.assertEqual((r["pct"], r["n"]), (100, 1))
        r = calc(item("Feature", "Criando Demandas"), [item("User Story", "Closed", area="GRC Builder\\Discovery")])
        self.assertEqual((r["pct"], r["board"]), (30, "iniciativas"))                       # sem tarefa no board de Inovacao: vale a coluna da iniciativa
    def test_feito_vale_100_mesmo_com_tarefas_em_deploy(self):
        r = calc(item("Feature", "Feito", "Feito"), [item("User Story", "Pronta para deploy")] * 3)
        self.assertEqual(r["pct"], 100)
    def test_fora_do_board_de_inovacao(self):
        for area in ("GRC Builder\\Discovery", "GRC Builder\\Run", "GRC Builder"):
            r = calc(item("Discovery", "Resolved", "Closed", area=area))
            self.assertEqual((r["pct"], r["board"]), (0, "fora"), area)
            self.assertIn("fora dos boards de Inovação e Delivery", r["detail"])
        self.assertEqual(R.board_progress_missing()["pct"], 0)
        self.assertIn("não encontrado", R.board_progress_missing()["detail"])
    def test_board_de_delivery_mesma_logica(self):
        DEL = "GRC Builder\\Delivery"
        for estado, pct in {"New": 10, "A fazer": 20, "Fazendo": 30, "Feito": 100}.items():
            self.assertEqual(calc(item("Feature", estado, estado, area=DEL))["pct"], pct, estado)
        # as colunas do Delivery equivalem por estado as da Inovacao
        for estado, col, pct in (("Em Desenvolvimento", "Em Desenvolvimento", 50), ("Aguardando Teste", "Aguardando Teste", 60), ("Aguardando PR", "Aguardando PR", 70),
                                 ("Em teste", "Em teste (Dev/QAS)", 80), ("Resolved", "Resolved", 90), ("Closed", "Closed", 100)):
            self.assertEqual(calc(item("User Story", col, estado, area=DEL))["pct"], pct, col)
    def test_clean_core_feature_de_delivery_com_tarefas(self):
        DEL = "GRC Builder\\Delivery"
        kids = [item("User Story", "Closed", "Closed", area=DEL)] * 3 + [item("User Story", "Em Desenvolvimento", "Em Desenvolvimento", area=DEL)] * 3 + [item("Spike", "Closed", "Closed", area=DEL)]
        r = calc(item("Feature", "Fazendo", "Fazendo", area=DEL), kids)
        self.assertEqual((r["pct"], r["n"]), (79, 7))                                     # (4x100 + 3x50) / 7 = 78,57
    def test_discovery_fora_usa_a_feature_de_entrega_vinculada(self):
        DEL = "GRC Builder\\Delivery"
        kids = [item("User Story", "Closed", "Closed", area=DEL)] * 3 + [item("User Story", "Em Desenvolvimento", "Em Desenvolvimento", area=DEL)] * 3 + [item("Spike", "Closed", "Closed", area=DEL)]
        desc = {200 + k: dict(f, **{"System.Parent": 8097}) for k, f in enumerate(kids)}
        top = {6464: item("Discovery", "Resolved", "Closed", area="GRC Builder\\Discovery"), 8097: item("Feature", "Fazendo", "Fazendo", area=DEL)}
        desc_fn = lambda p: list(desc) if p == 8097 else []
        r = R.board_progress_with_delivery(6464, top[6464], [{"id": 8097}], top, desc, desc_fn)
        self.assertEqual((r["pct"], r["board"]), (79, "entrega"))
        self.assertIn("#8097", r["detail"]); self.assertIn("Delivery", r["detail"])
        sem = R.board_progress_with_delivery(6464, top[6464], [], top, desc, desc_fn)         # sem entrega vinculada continua fora
        self.assertEqual((sem["pct"], sem["board"]), (0, "fora"))
        fora = {6464: top[6464], 9: item("Feature", "Fazendo", "Fazendo", area="GRC Builder\\Discovery")}
        self.assertEqual(R.board_progress_with_delivery(6464, fora[6464], [{"id": 9}], fora, {}, lambda p: [])["board"], "fora")   # entrega tambem fora: nada a medir
    def test_coluna_sem_regra_e_tipo_sem_regra(self):
        self.assertEqual(calc(item("Feature", "Coluna Nova"))["pct"], 0)
        self.assertIn("sem regra", calc(item("Feature", "Coluna Nova"))["detail"])
        self.assertEqual(calc(item("Arquitetura", "Fazendo", "Active"))["pct"], 0)
    def test_sem_coluna_usa_o_estado(self):
        self.assertEqual(calc(item("User Story", None, "Resolved"))["pct"], 90)
        self.assertEqual(calc(item("User Story", None, "Em Desenvolvimento"))["pct"], 50)
        self.assertEqual(calc(item("Bug", None, "Aguardando Teste"))["pct"], 60)
    def test_partes_somam_o_percentual(self):
        for pct_col in ("New", "Em Apresentação", "Pronta pra Downstream", "Feito"):
            r = calc(item("Feature", pct_col)); self.assertEqual(sum(r["parts"].values()), r["pct"])
        r = calc(item("Feature", "Fazendo"), [item("User Story", "Em teste")]); self.assertEqual(sum(r["parts"].values()), 80)

class Lote(unittest.TestCase):
    def test_batch_fetch_omite_item_apagado(self):
        enviados = []
        def fake_run(cmd, **kw):
            enviados.append(json.loads(cmd[cmd.index("-d") + 1]))
            return mock.Mock(stdout=json.dumps({"count": 2, "value": [{"id": 1, "fields": {}}, None, {"id": 3, "fields": {}}]}))
        with mock.patch.object(R.subprocess, "run", fake_run), mock.patch.object(R.time, "sleep", lambda s: None):
            out = R.batch_fetch([1, 2, 3], ["System.Id"])
        self.assertEqual([x["id"] for x in out], [1, 3])
        self.assertEqual(enviados[0]["errorPolicy"], "Omit")

if __name__ == "__main__":
    unittest.main(verbosity=2)
