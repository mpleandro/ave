#!/usr/bin/env python3
"""Fase 2 de ponta a ponta: escolha do usuário → vídeo entregue → volta no editor.

Um comando só, para que a Fase 2 deixe de depender de alguém rodando as etapas
na ordem certa:

    uv run python helpers/phase2.py <videos_dir>/edit

O que ele faz, em ordem:
  1. lê as escolhas salvas na aba Estilo e grava dentro do edit-data.json
  2. monta o projeto HyperFrames (uma vez; nas próximas rodadas só atualiza)
  3. compõe a partir dos dados
  4. roda o `check` e PARA se houver erro — o linter já pegou coisas que sairiam
     em produção sem aviso nenhum (áudio mudo, 45s perdidos por render)
  5. renderiza — PRIMEIRO UMA AMOSTRA de 8–15s (`amostra.py`), costurada sobre
     o corte limpo na mesma posição; o vídeo inteiro só depois que o usuário
     aprovar a amostra (`--completo`, que o botão "Aprovar amostra" dispara)
  6. normaliza a loudness da entrega
  7. escreve os caminhos no state.json, que é como o editor descobre a Fase 2

A amostra existe porque o render da Fase 2 é o passo caro e o primeiro lugar
onde o estilo sob medida aparecia era o vídeo completo. Corte com menos de 20s
renderiza inteiro direto (a amostra seria quase o vídeo todo); `--completo`
pula a amostra; `--amostra 12.5-24` força uma janela.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
# ffmpeg completo garantido (o do sistema com zscale, ou o estático do pip) — ver ffbin.py
sys.path.insert(0, str(Path(__file__).resolve().parent))
import ffbin  # noqa: E402
ffbin.garantir()
# Node >= 22 na frente do PATH (o do sistema, ou o do editor em ~/.avelin/node) — ver nodebin.py
import nodebin  # noqa: E402
nodebin.garantir()

HELPERS = Path(__file__).resolve().parent
sys.path.insert(0, str(HELPERS))
import progress  # noqa: E402
import amostra  # noqa: E402

# Para onde reportar falha. Um canal de progresso que só sabe reportar
# sucesso deixa a tela em "processando…" para sempre quando o processo morre
# — e morrer é exatamente quando o usuário mais precisa saber.
_EDIT: Path | None = None

SKILL = Path(__file__).resolve().parent.parent
HF = ["npx", "--yes", "hyperframes@0.7.109"]
ENV = {**os.environ, "HYPERFRAMES_SKIP_SKILLS": "1"}

# Estilos que já existem de verdade. A aba Estilo oferece mais do que isto; um
# pedido fora desta lista precisa falhar com nome, não renderizar outra coisa.
PORTED_CAPTIONS = {"karaoke", "simples", "fina", "serifada", "classica", "scatter", "stacked",
                   "pop", "popLinha", "popBloco", "revelar", "editorial", "dinamico"}
# os dezenove do motor `palavra` (marcador…barra) são portados desde que o motor
# existe — sem esta linha o portão os recusava, enquanto a aba e o compositor
# os tratavam como prontos
try:
    PORTED_CAPTIONS |= {k for k, v in json.loads(
        (Path(__file__).resolve().parent.parent / "assets" / "styles" / "variants.json")
        .read_text())["styles"].items() if v.get("css") == "palavra"}
except (OSError, KeyError, json.JSONDecodeError):
    pass
# as LEGENDAS PRIVADAS (~/.avelin/legendas, fora do repositório) também estão
# prontas: quem as monta é o motor delas, que o compositor chama pelo nome
try:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import legendas_privadas as _LP
    PORTED_CAPTIONS |= _LP.ids()
except Exception:   # noqa: BLE001 — pasta pessoal quebrada não derruba a Fase 2
    pass
PORTED_HEADLINES = {"outline", "texto", "card", "realce", "misto", "fina",
                    "bloco", "etiqueta", "manuscrito", "gigante",
                    "relevo", "grifo", "contorno_duplo", "tarjas", "vidro"}

LOUDNORM = "loudnorm=I=-14:TP=-1:LRA=11"


def adopt_legacy_data(edit: Path, proj: Path) -> None:
    """Traz `edit/remotion/public/` para a raiz do projeto HyperFrames.

    Os dados moravam num `public/` porque o Remotion SERVIA essa pasta; o
    HyperFrames não serve nada — ele resolve mídia a partir da raiz do projeto.
    Manter as duas pastas não era só nome feio: a composição procura os arquivos
    em `<proj>/<src>` (vídeo, `sfx/`, imagens) enquanto o pipeline os escrevia em
    `<edit>/remotion/public/<src>`, então NENHUM `src` de edit-data resolvia. A
    pasta antiga fica vazia e é removida; nada é sobrescrito.
    """
    legacy = edit / "remotion" / "public"
    if not legacy.is_dir():
        return
    proj.mkdir(parents=True, exist_ok=True)
    moved = 0
    for item in sorted(legacy.iterdir()):
        dest = proj / item.name
        if dest.exists() or dest.is_symlink():
            continue                      # o novo já existe: ele manda
        shutil.move(str(item), str(dest))
        moved += 1
    for d in (legacy, legacy.parent):     # só saem se ficaram vazias
        try:
            d.rmdir()
        except OSError:
            pass
    if moved:
        print(f"  {moved} arquivo(s) de remotion/public → hyperframes/")


def run(cmd, cwd=None, quiet=False, allow_fail=False):
    """Executa e aborta em falha — salvo quando o código de saída É a resposta.

    O `check` sai com 1 quando encontra erro, que é informação, não acidente:
    abortar aqui impedia a lógica de tolerância logo abaixo de sequer rodar, e
    a Fase 2 morria antes de decidir se o erro importava.
    """
    r = subprocess.run(cmd, cwd=cwd, env=ENV,
                       capture_output=quiet, text=True)
    if r.returncode != 0 and not allow_fail:
        if quiet and r.stderr:
            print(r.stderr[-2000:], file=sys.stderr)
        msg = f"falhou: {' '.join(str(c) for c in cmd[:3])}… (código {r.returncode})"
        if _EDIT:
            progress.fail(_EDIT, msg)
        sys.exit(msg)
    return r


def render(cmd: list, cwd: Path) -> None:
    """O render, com a saída lida. O HyperFrames é "best-effort": um script de
    estilo que não carrega vira AVISO e o vídeo sai inteiro, só que sem a
    animação — medido: `explicativo.js` faltando no projeto, "Render complete",
    e a moldura parada no primeiro quadro. Erro de página é falha, não aviso."""
    proc = subprocess.Popen(cmd, cwd=cwd, env=ENV, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)
    ruins = []
    for linha in proc.stdout:
        sys.stdout.write(linha)
        if "PAGEERROR" in linha or "script_failure" in linha:
            ruins.append(linha.strip())
    proc.wait()
    if proc.returncode != 0 or ruins:
        msg = ("o render acusou erro de script na página — a animação não rodou:\n  "
               + "\n  ".join(dict.fromkeys(ruins))) if ruins else \
              f"o render falhou (código {proc.returncode})"
        if _EDIT:
            progress.fail(_EDIT, msg[:300])
        sys.exit(msg)


def load(p: Path, default=None):
    return json.loads(p.read_text()) if p.exists() else default


def balance_two_lines(text: str) -> list[str]:
    """A headline é SEMPRE duas linhas — a quebra é onde as duas ficam mais
    parecidas em comprimento. Uma linha só deixa a segunda vazia e o bloco
    desequilibrado; três linhas não cabem no espaço que o estilo reserva."""
    # A BARRA é a quebra EXPLÍCITA. Antes só existia o equilíbrio automático,
    # que acerta o comprimento e erra o sentido: "Empreender não é pra / qualquer
    # um" tem duas linhas parelhas e parte a locução no lugar errado. Quem sabe
    # onde a frase respira é quem a escreveu.
    if "/" in text:
        # "/ /" (parte vazia) = MAIS ESPAÇO antes da linha seguinte: vira o
        # prefixo "§" que o compositor lê (`hl_marcas`), junto com os `+`/`-`
        # do começo da linha (±10% de corpo cada). Pedido do usuário, 2026-11.
        partes, gap = [], False
        for t in (x.strip() for x in text.split("/")):
            if not t:
                gap = bool(partes)
                continue
            partes.append(("§" if gap else "") + t)
            gap = False
        return (partes + ["", ""])[:max(2, min(len(partes), 4))]
    w = text.split()
    if len(w) < 2:
        return [text, ""]
    best, score = 1, None
    for i in range(1, len(w)):
        a, b = len(" ".join(w[:i])), len(" ".join(w[i:]))
        d = abs(a - b)
        if score is None or d < score:
            best, score = i, d
    return [" ".join(w[:best]), " ".join(w[best:])]


# Caracteres por segundo de leitura confortável — o mesmo padrão usado em
# legendagem profissional (~15-17 cps). Abaixo do piso de 3s um texto curto
# ("Responde aí") passaria rápido demais para ser lido, mesmo sozinho.
CPS_LEITURA = 16.0
DURACAO_MINIMA_LEITURA = 3.0


def tempo_leitura(texto: str) -> float:
    """Quanto tempo este texto precisa ficar na tela para ser lido.

    Existe porque nem headline nem Caixinha/Notícia tinham duração PADRÃO
    ligada ao próprio texto — a Caixinha sem `end` ficava "até o fim do
    vídeo" (medido: um projeto real saiu com a caixinha cobrindo os 2min17
    inteiros porque ninguém perguntou por quanto tempo ela devia durar, e o
    portão só exigia o TEXTO, nunca o TEMPO). Um piso de 3s existe pelo
    mesmo motivo: "Responde aí" sozinho passaria rápido demais mesmo lido.
    """
    return max(DURACAO_MINIMA_LEITURA, len(texto) / CPS_LEITURA)


def aplicar_posicoes(pick: dict, data: dict) -> None:
    """Posição da LEGENDA e posição + tamanho da HEADLINE, arrastados no vídeo.

    A legenda era arrastável desde 2026-08-15, e o número (`capDy`) viajava até
    aqui e PARAVA: ia para o state.json e nunca para o edit-data, então o
    render ignorava o arraste. A conversão espelha `CAP_ANCHOR`/`applyCapDy` do
    app.js, que é a prévia: estilos de rodapé medem da BASE em px (mais = mais
    alto), empilhado e disperso medem do CENTRO por fração (mais = mais baixo),
    o rotativo pela fração do centro. A régua tem quatro significados; usar um
    só mandaria metade dos estilos para o lado errado.

    A headline (`hookDx`/`hookDy`/`hookScale`) vai como `hook.dx/dy/scale`, e
    o `compose_shortform.py` aplica a mesma conta da prévia (ver
    `hook_posicao`). Voltar ao padrão LIMPA o que um arraste anterior gravou —
    senão o zero nunca chegaria ao vídeo.
    """
    caps = data.setdefault("captions", {})
    dy = float(pick.get("capDy") or 0)
    if dy:
        V = json.loads((SKILL / "assets" / "styles" / "variants.json").read_text())
        sid = caps.get("style") or "karaoke"
        st = (V.get("styles") or {}).get(sid) or {}
        if sid in ("stacked", "scatter"):
            caps["offsetY"] = round(float(st.get("offsetY", 0.5)) - dy / 1920, 4)
        elif sid == "rotativo":
            caps["offsetY"] = round(float((st.get("pal") or {}).get("centro", 0.5)) + dy / 1920, 4)
        elif sid not in ("editorial", "dinamico"):   # esses dois não se arrastam na prévia
            caps["paddingBottom"] = round(float(st.get("bottom") or V.get("bottom", 430)) + dy)
        caps["capDy"] = dy
    elif caps.pop("capDy", None):
        caps.pop("offsetY", None)
        caps.pop("paddingBottom", None)

    hook = data.get("hook")
    hx, hy = float(pick.get("hookDx") or 0), float(pick.get("hookDy") or 0)
    hk = float(pick.get("hookScale") or 1)
    if hx or hy or hk != 1:
        hook = data.setdefault("hook", {})
        hook.update({"dx": hx, "dy": hy, "scale": hk})
    elif hook:
        for k in ("dx", "dy", "scale"):
            hook.pop(k, None)


def apply_style_pick(edit: Path, data: dict) -> tuple[dict, bool]:
    """Traz o que o usuário escolheu na aba Estilo para dentro do edit-data."""
    pick = load(edit / "preview_style.json")
    if not pick:
        return data, False
    caps = data.setdefault("captions", {})
    if pick.get("captions") == "nenhuma":
        # "sem legenda" é desligar, não um estilo — gravado como style a
        # Fase 2 recusava o envio por "estilo não portado"
        caps["enabled"] = False
    elif pick.get("captions"):
        caps["style"] = pick["captions"]
        caps["enabled"] = True
    if pick.get("accent"):
        data["accent"] = pick["accent"]
    # DUAS cores, dois papeis: `color` e o corpo do texto, `accent` e o
    # destaque. O controle da principal ja existia na tela e no salvar, mas
    # morria aqui — escolher nao mudava nada no render, que e o pior tipo de
    # controle: o que responde ao clique e nao ao resultado.
    if pick.get("capColor"):
        data.setdefault("captions", {})["color"] = pick["capColor"]
    aplicar_posicoes(pick, data)
    elements = pick.get("elements") or {}
    for k, v in elements.items():
        data.setdefault("elements", {})[k] = v
    # NOTÍCIA é uma cartela de headline que virou elemento (disputava a mesma
    # zona alta que a Caixinha sem nenhuma arbitragem) — mas o motor de render
    # é o MESMO `hook.style`/`hook.lines` de qualquer outra cartela. A UI
    # trava as duas escolhas como mutuamente exclusivas (elLocked() em
    # app.js), então no máximo uma das duas chega aqui verdadeira.
    if elements.get("noticia"):
        data.setdefault("hook", {})["style"] = "noticia"
    elif pick.get("headline"):
        data.setdefault("hook", {})["style"] = pick["headline"]
    elif "headline" in pick:
        # "Sem headline" escolhido: DESLIGA. O popup da galeria manda o texto
        # pré-preenchido com o título do corte mesmo assim, e sem esta saída o
        # bloco abaixo ligava o hook com style None — a Fase 2 recusava
        # ("estilo de headline 'None' ainda não foi portado"), medido ao gerar
        # só legenda + CTA no "Trabalho, trabalho e o dinheiro nunca é meu".
        data["hook"] = {**data.get("hook", {}), "enabled": False}
    # O TEXTO da headline não tem mais campo na interface — o texto não é
    # estilo, é conteúdo, e chega depois por uma conversa (AskUserQuestion),
    # o MESMO protocolo da Caixinha/Notícia. `headlineText` só sobrevive aqui
    # como o canal pelo qual O AGENTE escreve a resposta em
    # `preview_style.json` antes de rodar a Fase 2 de novo — nunca a
    # interface. Sem texto, NÃO desligamos o hook: deixamos `style` gravado e
    # `lines` ausente, e é isso que `check_elements_filled()` usa pra barrar
    # a Fase 2 e pedir a pergunta, em vez de renderizar em silêncio sem
    # headline nenhuma.
    txt = (pick.get("headlineText") or "").strip()
    sem_headline = "headline" in pick and not pick.get("headline") and not elements.get("noticia")
    if txt and not sem_headline:
        hook = data.setdefault("hook", {})
        hook["lines"] = balance_two_lines(txt)
        hook["enabled"] = True
        # Tempo de leitura do texto, não um número fixo — ver tempo_leitura().
        hook.setdefault("endSec", round(tempo_leitura(txt), 2))
    if pick.get("edit"):
        data["editStyle"] = pick["edit"]
    # CAIXINHA DE PERGUNTAS: liga por `elements.caixinha`, não pela presença
    # de texto — o texto não tem mais campo na interface, e chega depois, por
    # uma conversa (AskUserQuestion, ver check_elements_filled()). Desligar
    # LIMPA o dado antigo: sem isto, trocar de elemento deixava `questionBox`
    # vazado para o próximo render (achado na investigação desta
    # reestruturação — trocar de "tipo de edição" no radio antigo não
    # limpava o campo escondido da Caixinha).
    if elements.get("caixinha"):
        cx = data.setdefault("questionBox", {})
        pergunta = (pick.get("caixaPergunta") or "").strip()
        if pergunta:
            cx["pergunta"] = pergunta
        chamada = (pick.get("caixaChamada") or "").strip()
        if chamada:
            cx["chamada"] = chamada
        cx.setdefault("start", 0.0)
        # SEM `end` explícito, `caixinha_markup()` (compose_shortform.py) usa
        # "fica até o fim do vídeo" — o padrão documentado ali, e o que
        # cobriu um vídeo inteiro de 2min17 num projeto real porque a
        # duração nunca foi perguntada nem calculada. Tempo de leitura do
        # texto completo (pergunta + chamada) substitui esse padrão por um
        # que sempre existe, sem depender de alguém lembrar de perguntar.
        if "end" not in cx and (cx.get("pergunta") or cx.get("chamada")):
            texto_completo = f"{cx.get('chamada', '')} {cx.get('pergunta', '')}".strip()
            cx["end"] = round(cx.get("start", 0.0) + tempo_leitura(texto_completo), 2)
    else:
        data.pop("questionBox", None)
    # ESTILO SALVO escolhido (helpers/estilos_salvos.py): fonte e cor dele
    # também valem. O envio comum não as aplica — a aba manda as de fábrica e
    # quem muda fonte e cor é o chat —, mas escolher "Reels da Marca" é pedir
    # o pacote inteiro, letra e cor inclusas.
    # MODO CORTE (editor dentro da galeria de cortes): não há chat no circuito,
    # então fonte e cor escolhidas na própria aba VALEM — é o único canal.
    modo_corte = bool(load(edit / "state.json", {}).get("modoCorte"))
    if pick.get("estiloSalvo") or modo_corte:
        hook = data.setdefault("hook", {})
        for de, para in (("fontMain", "fontMain"), ("fontAccent", "fontAccent"),
                         ("textColor", "color")):
            if pick.get(de):
                hook[para] = pick[de]
        if pick.get("capFont"):
            data.setdefault("captions", {})["fontMain"] = pick["capFont"]
        if pick.get("estiloSalvo"):
            data["estiloSalvo"] = pick["estiloSalvo"]
        else:
            data.pop("estiloSalvo", None)
    else:
        # escolha feita à mão depois de um salvo: o vídeo já não é mais ele
        data.pop("estiloSalvo", None)
    op = pick.get("explicativoOpcoes")
    if op and elements.get("explicativo"):
        ex = data.setdefault("explicativo", {})
        for k in ("base", "cabecaVaza", "fundo"):
            if k in op:
                ex[k] = op[k]
    # CTA DE FECHAMENTO (aba CTA). `modelo` vazio é "Nenhum" e LIMPA o dado —
    # mesma razão da Caixinha: trocar para nenhum não pode deixar o CTA da
    # rodada anterior vazado no render. Tempo e posição postos à mão no
    # edit-data sobrevivem à troca de modelo.
    if "cta" in pick:
        c = pick.get("cta") or {}
        if c.get("modelo"):
            cur = data.setdefault("cta", {})
            cur["modelo"] = c["modelo"]
            if (c.get("arroba") or "").strip():
                cur["arroba"] = c["arroba"].strip()
            if (c.get("descricao") or "").strip():
                cur["descricao"] = c["descricao"].strip()
        else:
            data.pop("cta", None)
    # EFEITO DO GANCHO (camada Headline, motor de efeitos). Vazio é "nenhum" e
    # LIMPA o dado; os parâmetros escritos à mão (texto da capa, manchetes)
    # sobrevivem à troca de tipo.
    if "ganchoEfeito" in pick:
        if pick.get("ganchoEfeito"):
            data.setdefault("ganchoEfeito", {})["tipo"] = pick["ganchoEfeito"]
        else:
            data.pop("ganchoEfeito", None)
    if pick.get("observation"):
        data["observation"] = pick["observation"]
    return data, True


def check_cta(data: dict, proj: Path) -> None:
    """O CTA que pede foto não entra sem foto — recusa pelo nome (Hard Rule 10).

    A foto do perfil é de QUEM FAZ, não do vídeo: a última enviada fica em
    `~/.avelin/cta/perfil.png` e vale para o projeto que ainda não tem a sua.
    O @ segue a mesma ordem: o do projeto, senão o `instagram` do brand.json.
    """
    import cta as C
    c = data.get("cta") or {}
    m = C.MODELOS.get(c.get("modelo") or "")
    if not m:
        if c.get("modelo"):
            sys.exit(f"\nCTA '{c['modelo']}' não existe. Modelos: {', '.join(C.MODELOS)}\n")
        return
    # ONDE O CTA ENTRA é leitura da fala, não regra fixa (pedido do usuário,
    # 2026-10-15): a chamada pode estar no meio do vídeo ("comenta aqui",
    # "salva esse vídeo"). Sem `momento` escolhido, recusa pelo nome — e sem
    # perguntar ao usuário: a IA lê, decide e grava.
    if c.get("start") is None and c.get("momento") is None and not c.get("momentoRevisado"):
        sys.exit(
            f"\nO CTA '{m['nome']}' está ligado e ainda não tem MOMENTO.\n"
            "NÃO pergunte ao usuário — leia a fala e decida:\n"
            "  1. cta.py momentos <edit>   → as chamadas para ação, com o segundo de cada\n"
            "  2. escolha a chamada de verdade (a que pede seguir/comentar/salvar — pode ser\n"
            "     no meio do vídeo) e grave edit-data.json → cta.momento: <segundo>;\n"
            "     sem chamada nenhuma, grave cta.momentoRevisado: true (o CTA fecha o vídeo)\n"
            "  3. rode a Fase 2 de novo.\n")
    # A foto salva entra também nos modelos em que ela é OPCIONAL (o
    # "Recuo para o app" desenha um avatar): sem ela sai um círculo vazio.
    salva = Path.home() / ".avelin" / "cta" / "perfil.png"
    if not C.foto_do_projeto(proj) and (m["foto"] or salva.exists()):
        if salva.exists():
            (proj / "cta").mkdir(parents=True, exist_ok=True)
            shutil.copy2(salva, proj / C.FOTO_REL)
            print(f"  CTA: usando a foto de perfil salva ({salva})")
        else:
            sys.exit(
                f"\nO CTA '{m['nome']}' precisa da foto do perfil, e o projeto não tem.\n"
                f"Peça ao usuário para subir na aba CTA do editor (arquivo, quadro do vídeo\n"
                f"ou print colado), ou grave você mesmo:\n"
                f"  uv run python helpers/cta.py foto <edit> <imagem>\n"
                f"  uv run python helpers/cta.py foto <edit> --quadro <segundos>\n")
    try:
        marca = json.loads((Path.home() / ".avelin" / "brand.json").read_text())
    except (OSError, json.JSONDecodeError):
        marca = {}
    # DESCRIÇÃO do perfil (só o "Cartão de perfil" pede): a do projeto, senão a
    # da marca (`brand.json → descricao`); sem nenhuma, recusa e manda perguntar.
    if m.get("descricao") and not (c.get("descricao") or "").strip():
        if (marca.get("descricao") or "").strip():
            c["descricao"] = marca["descricao"].strip()
        else:
            sys.exit(
                f"\nO CTA '{m['nome']}' está ligado, mas falta a DESCRIÇÃO do perfil "
                f"(ex.: \"IA + edição de vídeo\").\n"
                f"Pergunte ao usuário (AskUserQuestion) e escreva em edit-data.json → "
                f"cta.descricao (e em ~/.avelin/brand.json → descricao, para os próximos).\n")
    if m["foto"] and not (c.get("arroba") or "").strip():
        if (marca.get("instagram") or "").strip():
            c["arroba"] = marca["instagram"].strip()
        else:
            sys.exit(
                f"\nO CTA '{m['nome']}' está ligado, mas falta o @ do perfil.\n"
                f"Pergunte ao usuário (AskUserQuestion) e escreva em edit-data.json → "
                f"cta.arroba (e em ~/.avelin/brand.json → instagram, para os próximos).\n")


def _cartela_ids() -> set[str]:
    """Os ids de headline cujo motor é `cartela` (`variants.json`).

    `PORTED_HEADLINES` foi escrita antes do motor `cartela` existir e nunca
    ganhou os ids dele — sem isto, qualquer cartela (Notícia incluída)
    passaria por `apply_style_pick()` só para `check_supported()` barrá-la
    como "não portada" logo depois, mesmo com o motor inteiro implementado.
    """
    try:
        v = json.loads((SKILL / "assets" / "styles" / "variants.json").read_text())
    except (OSError, json.JSONDecodeError):
        return set()
    return {k for k, s in (v.get("headlines") or {}).items() if s.get("motor") == "cartela"}


def check_supported(data: dict) -> None:
    caps = data.get("captions", {})
    style = caps.get("style", "karaoke")
    if caps.get("enabled", True) and style not in PORTED_CAPTIONS:
        sys.exit(
            f"\nO estilo de legenda '{style}' ainda não foi portado.\n"
            f"Prontos: {', '.join(sorted(PORTED_CAPTIONS)) or '(nenhum)'}\n"
            f"Escolha um dos prontos na aba Estilo, ou peça o port deste.\n"
        )
    hook = data.get("hook", {})
    if hook.get("enabled") and hook.get("style") not in (PORTED_HEADLINES | _cartela_ids()):
        sys.exit(
            f"\nO estilo de headline '{hook.get('style')}' ainda não foi portado, "
            f"e o hook está ligado.\nDesligue o hook ou peça o port.\n"
        )


def check_elements_filled(data: dict) -> None:
    """Caixinha, Notícia e agora Headline perderam a caixa de texto da
    interface (a aba Estilo só escolhe layout/liga o elemento) — o conteúdo
    nasce de uma conversa, o MESMO protocolo que o Broll Overlay já seguia.
    Escolher o estilo/ligar o elemento sem o texto correspondente não é erro
    do usuário: é o sinal para o agente rodando a sessão perguntar via
    `AskUserQuestion` e escrever a resposta aqui antes de rodar a Fase 2 de
    novo.
    """
    els = data.get("elements") or {}
    if els.get("caixinha") and not (data.get("questionBox") or {}).get("pergunta"):
        sys.exit(
            "\nA Caixinha de perguntas está ligada, mas falta a pergunta.\n"
            "Pergunte ao usuário (AskUserQuestion) qual é a pergunta — e, se "
            "quiser, a chamada do adesivo — e escreva em edit-data.json → "
            "questionBox.pergunta / .chamada antes de rodar a Fase 2 de novo.\n"
        )
    if els.get("noticia") and not (data.get("hook") or {}).get("lines"):
        sys.exit(
            "\nA Notícia está ligada, mas falta o texto da manchete.\n"
            "Pergunte ao usuário (AskUserQuestion) o texto e escreva em "
            "edit-data.json → hook.lines antes de rodar a Fase 2 de novo.\n"
        )
    # HEADLINE de verdade (nem Caixinha nem Notícia, que têm gate próprio
    # acima e NÃO usam headline — mesma zona alta, mutuamente exclusivas em
    # elLocked() no app.js): estilo escolhido na aba, texto ausente.
    hook = data.get("hook") or {}
    if (hook.get("style") and hook.get("style") != "noticia"
            and not els.get("caixinha") and not els.get("noticia")
            and not hook.get("lines")):
        sys.exit(
            "\nUm estilo de headline foi escolhido, mas falta o texto.\n"
            "Leia o transcrito do corte aprovado, redija 2–3 candidatas de "
            "headline (curiosity gap / claim forte / número / urgência) e "
            "pergunte ao usuário com AskUserQuestion (Other pra ele ditar a "
            "própria frase) — depois escreva a escolhida em edit-data.json → "
            "hook.lines (e hook.enabled: true) antes de rodar a Fase 2 de "
            "novo.\n"
        )


# ANIMAÇÃO EM TEXTO / EM 3D — formatos da aba Estilo cujo render é SOB MEDIDA.
# A especificação de cada um (o que o espectador vê, ritmo, paleta, peças) mora
# em assets/estilos-animacao/<pasta>/ESTILO.md; as cenas nascem como gráficos
# próprios em `compositions/` montados por `brollGraphics[]`, sincronizados
# pelos carimbos de `transcripts/cut_mapped.json`. Enquanto elas não existirem
# a Fase 2 RECUSA PELO NOME (Hard Rule 10) — renderizar o vídeo "limpo" no
# lugar entregaria outro formato com o nome deste.
ANIMACOES = {
    "animTexto": ("Animação em Texto", "text-anim"),
    "anim3d": ("Animação em 3D", "edit-3d"),
}


def preparar_cabeca_vaza(edit: Path, data: dict, cenas: list, X) -> None:
    """CABEÇA VAZANDO A BORDA DO CARD — recorta os trechos de card.

    Só com recorte APROVADO (`recorte.py aprovar`, depois do teste de 5s ou da
    dispensa dele — a pergunta do SKILL.md). Cada trecho é recortado uma vez e
    reaproveitado: mudar texto ou cena não recorta de novo."""
    ex = data.get("explicativo") or {}
    if not ex.get("cabecaVaza"):
        return
    base = ex.get("base") or X.prefs().get("base", "card")
    if base != "card":
        print("  aviso: cabeça vazando só existe com a base em card — ignorada")
        return
    man = edit / "recorte" / "recorte.json"
    aprovado = (json.loads(man.read_text()) if man.exists() else {}).get("aprovado")
    if not aprovado:
        sys.exit(
            "\nCabeça vazando pedida, e o recorte ainda não foi aprovado.\n"
            "Pergunte com AskUserQuestion se o usuário quer o teste de 5s (SKILL.md,\n"
            "'Recorte de fundo'): recorte.py teste <edit>  → mostre a folha →\n"
            "recorte.py aprovar <edit> --motor rvm   (ou aprove direto, se ele dispensar)\n")
    # INSTALAÇÃO GRADUAL: o recorte (torch + RVM, ~2 GB) entra agora, na
    # primeira vez — com a etapa na tela de carregamento, que é o que separa
    # "instalando" de "travou" num download desse tamanho.
    import instalar
    if not instalar.garantir("recorte", progresso=lambda t: progress.step(edit, detail=t)):
        sys.exit("o recurso de recorte não ficou pronto — rode: "
                 "uv run python helpers/instalar.py recorte")
    duracao = X.sonda(edit / "preview.mp4")[2]
    janelas = [(b["start"], b["end"]) for b in X.blocos(cenas, duracao, base)
               if b["layout"] == "card"]
    for i, (a, b) in enumerate(janelas, 1):
        progress.step(edit, detail=f"recortando a cabeça — trecho {i} de {len(janelas)}")
        run([sys.executable, str(HELPERS / "recorte.py"), "processar", str(edit),
             "--inicio", f"{a:.3f}", "--fim", f"{b:.3f}", "--fundo-novo"])
    # o renderer resolve `src` a partir da raiz do projeto
    link = edit / "hyperframes" / "recorte"
    if not link.exists():
        link.symlink_to(edit / "recorte")


def check_explicativo(data: dict, edit: Path) -> None:
    """Moldura explicativa escolhida e sem roteiro: recusa pelo nome, com o
    caminho. O roteiro sai da LEITURA da fala — não há padrão que o substitua."""
    if not (data.get("elements") or {}).get("explicativo"):
        return
    if (data.get("explicativo") or {}).get("cenas"):
        return
    sys.exit(
        "\nO formato 'Moldura explicativa' foi escolhido — o roteiro de cenas é "
        "escrito lendo a fala.\n"
        "  1. preferências (perguntar UMA vez na vida, com AskUserQuestion):\n"
        "     explicativo.py prefs  → formatos liberados e intensidade\n"
        "  2. explicativo.py fala <edit>  → a fala em frases, com gatilhos\n"
        "  3. escreva edit-data.json → explicativo.cenas e rode\n"
        "     explicativo.py validar <edit> --gravar  (mostre a tabela ao usuário)\n"
        "  4. rode a Fase 2 de novo — a amostra mostra as transições reais.\n")


def check_animacao(data: dict, edit: Path) -> None:
    check_explicativo(data, edit)
    els = data.get("elements") or {}
    for fid, (nome, pasta) in ANIMACOES.items():
        if not els.get(fid):
            continue
        if fid == "anim3d":
            # quem escolhe na tela não abre terminal: instala aqui, na primeira vez
            import instalar
            if not instalar.garantir("anim3d", progresso=lambda t: progress.step(edit, detail=t)):
                sys.exit("\nA instalação das bibliotecas da Animação em 3D falhou — "
                         "rode helpers/instalar.py anim3d e veja o erro.\n")
        if not data.get("brollGraphics"):
            spec = HELPERS.parent / "assets" / "estilos-animacao" / pasta / "ESTILO.md"
            roteiro = ("\nNa Animação em 3D: leia o ASSUNTO do vídeo e proponha um roteiro "
                       "visual de 4–6 momentos (instante, frase, elemento) — NÃO copie os "
                       "efeitos técnicos da referência. Na primeira vez do usuário, o "
                       "roteiro vai para aprovação antes do render.\n") if fid == "anim3d" else ""
            sys.exit(
                f"\nO formato '{nome}' foi escolhido — as cenas dele são sob medida.{roteiro}\n"
                f"Leia {spec}, monte as cenas em <projeto>/compositions/<id>.html "
                f"sincronizadas com transcripts/cut_mapped.json, liste-as em "
                f"edit-data.json → brollGraphics[] e rode a Fase 2 de novo.\n"
            )


def check_efeitos(data: dict, edit: Path) -> None:
    """EFEITOS DE CONTEÚDO previstos pelo formato e sem lugar escrito: recusa
    pelo nome, com o caminho. Movimento (zoom digital, zoom através) o motor
    posiciona sozinho; conteúdo (checklist, gráfico, celular, interface) tem
    TEXTO, e texto nasce da leitura da fala — mas sem perguntar ao usuário:
    a regra é aprovação automática, ele remove no editor o que não quiser."""
    import efeitos as F
    conteudo = [t for t in F.ligados(data) if F.CATALOGO[t]["camada"] == "efeitos"]
    if not conteudo or data.get("efeitosRevisados"):
        return
    if any(e.get("tipo") in conteudo for e in (data.get("efeitos") or [])):
        return
    sys.exit(
        f"\nO formato '{F.formato_de(data)}' prevê efeitos automáticos de conteúdo "
        f"({', '.join(conteudo)}), e eles ainda não têm lugar.\n"
        "NÃO pergunte ao usuário — é aprovação automática:\n"
        "  1. efeitos.py candidatos <edit>   → a fala, com o efeito que cada frase pede\n"
        "  2. escreva edit-data.json → efeitos[] (um efeito de conteúdo por vez, só onde a\n"
        "     fala pede de verdade — ver references/shortform.md, 'Efeitos'); se nenhum\n"
        "     trecho pedir, grave efeitosRevisados: true\n"
        "  3. efeitos.py validar <edit> --gravar\n"
        "  4. rode a Fase 2 de novo.\n")


def preparar_recorte_efeitos(edit: Path, data: dict) -> None:
    """Recorta os trechos que os efeitos pedem (atrás do apresentador, quebra
    de moldura, fundo trocado, caderno). Aprovação automática: sem motor
    aprovado, aprova o `rvm` — o teste de 5s continua disponível a pedido."""
    import efeitos as F
    import explicativo as _X
    dur = _X.sonda(edit / "preview.mp4")[2]
    try:
        ws = _X.palavras(edit)
    except SystemExit:
        ws = []
    itens, erros, _ = F.resolver(data, ws, dur)
    if erros:
        sys.exit("efeitos com erro:\n  " + "\n  ".join(erros)
                 + "\n(efeitos.py validar <edit> mostra a tabela)")
    janelas = F.janelas_recorte(data, itens, dur)
    if not janelas:
        return
    import instalar
    if not instalar.garantir("recorte", progresso=lambda t: progress.step(edit, detail=t)):
        sys.exit("o recurso de recorte não ficou pronto — rode: "
                 "uv run python helpers/instalar.py recorte")
    man = edit / "recorte" / "recorte.json"
    if not (json.loads(man.read_text()) if man.exists() else {}).get("aprovado"):
        print("  recorte: aprovando o motor rvm (aprovação automática)")
        run([sys.executable, str(HELPERS / "recorte.py"), "aprovar", str(edit), "--motor", "rvm"],
            quiet=True)
    for i, (a, b, novo) in enumerate(janelas, 1):
        progress.step(edit, detail=f"recortando a pessoa — trecho {i} de {len(janelas)}")
        run([sys.executable, str(HELPERS / "recorte.py"), "processar", str(edit),
             "--inicio", f"{a:.3f}", "--fim", f"{b:.3f}"] + (["--fundo-novo"] if novo else []))
    link = edit / "hyperframes" / "recorte"
    if not link.exists():
        link.symlink_to(edit / "recorte")


def preparar_vertigo(edit: Path, data: dict) -> bool:
    """VERTIGO (efeito do gancho): o dolly zoom é efeito de PIXEL — fundo
    recuando com a pessoa parada não se faz em CSS. Gravado numa cópia do corte
    pelo anim3d_fx.py (o mesmo caminho da Animação em 3D) e usado como vídeo
    base (`baseVideo`). Reaproveita a cópia enquanto o corte e a janela não
    mudarem. Devolve True quando mexeu no edit-data."""
    import efeitos as F
    g = F.gancho(data)
    if not g or g["tipo"] != "vertigo":
        if data.get("baseVideo") == "preview_vertigo.mp4":
            data.pop("baseVideo")
            return True
        return False
    if data.get("baseVideo") and data["baseVideo"] != "preview_vertigo.mp4":
        print("  aviso: vertigo ignorado — o vídeo base já é outro "
              f"({data['baseVideo']}, Animação em 3D)")
        return False
    import instalar
    if not instalar.garantir("anim3d", progresso=lambda t: progress.step(edit, detail=t)):
        sys.exit("o vertigo precisa das bibliotecas da Animação em 3D — rode: "
                 "uv run python helpers/instalar.py anim3d")
    plano = {"base": "preview.mp4", "saida": "preview_vertigo.mp4",
             "janelas": [{"fx": "vertigo", "start": g["start"], "end": g["end"]}]}
    pasta = edit / "fx3d"
    pasta.mkdir(exist_ok=True)
    pp = pasta / "vertigo_plano.json"
    saida = edit / "preview_vertigo.mp4"
    igual = pp.exists() and json.loads(pp.read_text()) == plano
    if not (igual and saida.exists() and saida.stat().st_mtime > (edit / "preview.mp4").stat().st_mtime):
        pp.write_text(json.dumps(plano))
        progress.step(edit, detail="gravando o vertigo no vídeo base")
        run([sys.executable, str(HELPERS / "anim3d_fx.py"), str(edit), "--plano", str(pp)])
    data["baseVideo"] = "preview_vertigo.mp4"
    return True


def scaffold(proj: Path, cut: Path) -> None:
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "package.json").write_text(
        json.dumps({"name": "ave-fase2", "private": True, "type": "module"}, indent=2))
    (proj / "hyperframes.json").write_text(json.dumps({
        "paths": {"blocks": "compositions", "components": "compositions/components",
                  "assets": "assets"},
        "media": {"autoProxy": True},
    }, indent=2))
    link = proj / "preview.mp4"
    if link.is_symlink() or link.exists():
        link.unlink()
    # symlink: o corte pode ter centenas de MB e é o mesmo arquivo
    link.symlink_to(cut.resolve())


def deliver(rendered: Path, final: Path, velocidade: float = 1.0) -> None:
    """Normaliza a loudness da entrega (-14 LUFS / -1 dBTP / LRA 11).

    A Fase 1 já normaliza o preview.mp4, mas a Fase 2 acrescenta trilha e efeitos —
    a mistura final é outra, então o alvo tem que ser reaferido na saída, não
    herdado da entrada.

    `velocidade` (edit-data → "velocidade", ex.: 1.1) acelera a ENTREGA inteira:
    imagem por `setpts`, som por `atempo` (tom preservado). É aqui, e não no
    corte, porque a legenda é posicionada palavra a palavra no relógio do corte
    — acelerar o preview.mp4 desalinharia cada palavra. Acelerando o render já
    composto, legenda, gráficos, efeitos e trilha andam juntos. O preço: a
    entrega tem outro relógio que a linha do tempo do editor (marcações feitas
    sobre o vídeo final caem ~10% mais cedo no corte).
    """
    if abs(velocidade - 1.0) < 1e-3:
        run(["ffmpeg", "-y", "-v", "error", "-i", str(rendered),
             "-c:v", "copy", "-af", LOUDNORM, "-c:a", "aac", "-b:a", "192k",
             str(final)], quiet=True)
        return
    v = float(velocidade)
    run(["ffmpeg", "-y", "-v", "error", "-i", str(rendered),
         "-filter_complex", f"[0:v]setpts=PTS/{v}[v];[0:a]atempo={v},{LOUDNORM}[a]",
         "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-crf", "16", "-preset", "medium",
         "-pix_fmt", "yuv420p", "-color_primaries", "bt709", "-color_trc", "bt709",
         "-colorspace", "bt709", "-color_range", "tv", "-r", "30",
         "-c:a", "aac", "-b:a", "192k", str(final)], quiet=True)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("edit", type=Path, help="<videos_dir>/edit")
    ap.add_argument("--style", help="força um estilo de legenda (ignora a aba)")
    ap.add_argument("--end", type=float, help="compõe só os N primeiros segundos")
    ap.add_argument("--amostra", nargs="?", const="auto", metavar="S-E",
                    help="renderiza só uma amostra (padrão em cortes ≥ 20s); "
                         "sem valor escolhe a janela, `12.5-24` força uma")
    ap.add_argument("--completo", action="store_true",
                    help="renderiza o vídeo inteiro (amostra aprovada ou dispensada)")
    args = ap.parse_args()

    edit = args.edit.resolve()
    # `ai=True`: a Fase 2 e o passo que gasta TOKEN, e a interface pinta
    # esse caso diferente. O usuario pediu para saber quando a IA esta
    # trabalhando justamente porque e o unico custo dele que nao e tempo.
    global _EDIT
    _EDIT = edit
    progress.begin(edit, "fase2", "Fase 2 — montando e renderizando", ai=True)
    cut = edit / "preview.mp4"
    if not cut.exists():
        # O proxy existir e o corte não é o caso comum, e merece a mensagem
        # certa: a Fase 1 rodou, só não foi aprovada ainda. Compor a Fase 2 em
        # cima do proxy entregaria 720p sem ninguém notar — o render sai limpo e
        # a perda só aparece no arquivo publicado.
        if (edit / "preview_proxy.mp4").exists():
            sys.exit(
                f"só existe o proxy ({edit / 'preview_proxy.mp4'}, 720p) — a Fase 2\n"
                f"compõe sobre o corte APROVADO. Aprove a Fase 1 e encode uma vez:\n"
                f"  render.py edl.json -o {edit / 'preview.mp4'} --no-subtitles"
            )
        sys.exit(f"não achei o corte aprovado em {cut} — a Fase 1 precisa ter rodado")

    proj = edit / "hyperframes"
    adopt_legacy_data(edit, proj)
    # Um destino só. A composição resolve `src`, `sfx/` e o vídeo a partir da
    # RAIZ do projeto, então os dados moram nela — sem `public/`, que era uma
    # exigência do servidor do Remotion e não do HyperFrames.
    pub = proj
    data_path = pub / "edit-data.json"
    caps_path = pub / "captions.json"
    if not caps_path.exists():
        # Gerar aqui em vez de desistir. Elas são DERIVADAS do corte, não uma
        # escolha do usuário — exigi-las prontas fazia o comando "faz tudo"
        # parar no primeiro passo.
        #
        # A ORIGEM é o transcrito das FONTES, deslocado pelo EDL — não uma
        # segunda transcrição do preview.mp4. As duas passadas erram em lugares
        # diferentes, e a segunda é a que vira legenda queimada: nesta série
        # ela trocou "trabalhar" por "avaliar" e a frase continuou gramatical.
        # Mapeando, o texto que o usuário lê e edita na Fase 1 é o MESMO que
        # entra no vídeo — que é a premissa de editar por transcrição.
        print("  legendas ausentes — gerando do corte…")
        progress.step(edit, detail="montando as legendas a partir do EDL")
        cut = edit / (load(edit / "state.json", {}).get("video") or "preview.mp4")
        if not cut.exists():
            sys.exit(f"não achei o corte em {cut}")
        tr = edit / "transcripts" / "cut_mapped.json"
        edl_ok = (edit / "edl.json").exists()
        if edl_ok and not tr.exists():
            run([sys.executable, str(HELPERS / "cut_transcript.py"), str(edit),
                 "-o", str(tr)], quiet=True)
        if not tr.exists() or not json.loads(tr.read_text()).get("words"):
            # Sem EDL (corte trazido de fora) não há o que mapear — aí sim
            # transcreve, e diga que está no caminho de menor confiança.
            print("  sem EDL para mapear — transcrevendo o corte (menos confiável)")
            tr = edit / "transcripts" / "cut.json"
            if not tr.exists():
                run([sys.executable, str(HELPERS / "transcribe.py"), str(cut),
                     "--edit-dir", str(edit), "--language", "pt"], quiet=True)
        pub.mkdir(parents=True, exist_ok=True)
        run([sys.executable, str(HELPERS / "captions_words.py"),
             "--transcript", str(tr), "-o", str(caps_path)], quiet=True)
        if not caps_path.exists():
            sys.exit("falhou ao gerar as legendas do corte")

    data = load(data_path, {})
    data, picked = apply_style_pick(edit, data)
    if args.style:
        data.setdefault("captions", {})["style"] = args.style
    check_supported(data)
    check_elements_filled(data)
    check_cta(data, proj)
    # roteiro da moldura explicativa: os tempos resolvidos (frase → segundo)
    # ficam GRAVADOS — é o que a pista "Cenas" do editor desenha
    if (data.get("explicativo") or {}).get("cenas"):
        import explicativo as _X
        _cenas, _erros, _ = _X.resolver(data, _X.palavras(edit), 1e9, _X.prefs())
        if _erros:
            sys.exit("roteiro da moldura explicativa com erro:\n  " + "\n  ".join(_erros)
                     + "\n(explicativo.py validar <edit> mostra a tabela)")
        data["explicativo"]["cenas"] = _cenas
        preparar_cabeca_vaza(edit, data, _cenas, _X)
    data_path.parent.mkdir(parents=True, exist_ok=True)
    data_path.write_text(json.dumps(data, ensure_ascii=False, indent=2))
    # depois de gravar: a escolha do formato tem de sobreviver à recusa, senão
    # o agente que vai montar as cenas não sabe qual formato foi pedido
    check_animacao(data, edit)
    # EFEITOS: depois de gravar, pela mesma razão — o agente que vai escrever
    # `efeitos[]` lê o formato escolhido do edit-data
    check_efeitos(data, edit)
    preparar_recorte_efeitos(edit, data)
    if preparar_vertigo(edit, data):
        data_path.write_text(json.dumps(data, ensure_ascii=False, indent=2))
    if picked:
        print("  escolhas da aba Estilo aplicadas")
        progress.step(edit, detail="escolhas da aba Estilo aplicadas")

    # VÍDEO BASE ALTERNATIVO (`baseVideo` no edit-data, relativo ao edit/): a
    # cópia do corte com os efeitos de pixel da Animação em 3D já gravados
    # (helpers/anim3d_fx.py → preview_fx.mp4). Só a COMPOSIÇÃO a usa — rosto,
    # faixa segura da legenda e caixinha continuam medidos no corte original,
    # que é onde o rosto existe em todo quadro (no efeito "nuvem" ele vira
    # pontos e o detector se perderia).
    base_alt = data.get("baseVideo")
    if base_alt and (edit / base_alt).exists():
        print(f"  vídeo base: {base_alt} (efeitos gravados)")
        scaffold(proj, edit / base_alt)
    else:
        scaffold(proj, cut)

    compose = [sys.executable, str(SKILL / "helpers" / "compose_shortform.py"),
               str(data_path), "--captions", str(caps_path),
               "-o", str(proj / "index.html")]
    if edit.joinpath("edl.json").exists():
        compose += ["--edl", str(edit / "edl.json")]

    # O empilhado é o único estilo com passo de preparação: um "diretor" agrupa
    # as palavras em deixas curtas, escolhe qual leva o acento serifado laranja
    # e marca as que ficam sozinhas ou circuladas. Gerado aqui quando falta, em
    # vez de exigir que alguém lembre da ordem.
    # A perseguição do olhar precisa do rastreio de rosto. Gerado aqui quando
    # falta, em vez de a composição sair sem o efeito e ninguém notar.
    # TELA DIVIDIDA: MEDIR O ROSTO, sempre — antes era o único caso em que não se
    # media. O `variants.json` traz um par zoom/foco herdado do projeto de
    # origem, calibrado para uma cabeça começando em y=455; num take com o
    # cabelo em y=38 a faixa cobria testa e olhos. E a cabeça se move entre
    # tomadas (~170px medidos), então nem um valor por PROJETO serve: é por
    # janela. Sem rosto detectável cada janela cai no padrão, dito no relatório.
    if data.get("splitInserts"):
        progress.step(edit, detail="medindo o enquadramento da tela dividida")
        run([sys.executable, str(SKILL / "helpers" / "split_focus.py"),
             str(edit), "--aplicar"], allow_fail=True)
        data = load(pub / "edit-data.json", data) or data

    if (data.get("elements") or {}).get("tracking") and not data.get("splitInserts"):
        track = pub / "track.json"
        if not track.exists():
            print("  rastreando o rosto…")
            progress.step(edit, detail="rastreando o rosto")
            run([sys.executable, str(SKILL / "helpers" / "face_track.py"),
                 str(cut), "-o", str(track)])

    # A LEGENDA NÃO PODE CAIR NO ROSTO — regra do usuário (2026-08-19), medida.
    # O `offsetY` de fábrica de cada estilo é uma média de material nenhum: no PV
    # o `dinamico` nasce a 47% e o queixo do apresentador está a 51,6%, ou seja,
    # texto na boca. `caption_safe.py` mede o queixo (p90, não o máximo: um quadro
    # de detecção duvidosa jogaria a legenda no rodapé) e escreve `captions.offsetY`.
    # Só age quando o estilo é de BLOCO CENTRAL; karaokê e estáticas já nascem
    # ancoradas no rodapé, longe da cabeça. Valor posto à mão vence a medição.
    # Vale para TODOS os estilos, não só os de bloco central. Um rosto baixo no
    # quadro (plano fechado, pessoa sentada no canto de baixo) põe o queixo
    # abaixo do topo da legenda de rodapé também — e o caption_safe agora
    # responde "nada a mexer" quando a posição de fábrica já está certa, que é
    # o caso comum. Medir sempre e corrigir só quando precisa é mais barato que
    # manter uma lista de quem participa da regra, que envelhece a cada estilo
    # novo (e envelheceu: o `rotativo` nasce no CENTRO do quadro).
    caps = data.get("captions") or {}
    if caps.get("enabled", True) and "offsetY" not in caps and "paddingBottom" not in caps:
        print("  medindo a faixa segura da legenda…")
        progress.step(edit, detail="medindo a faixa segura da legenda")
        run([sys.executable, str(SKILL / "helpers" / "caption_safe.py"), str(edit), "--aplicar"],
            allow_fail=True)
        # relê o arquivo: quem escreveu a medida foi o helper, noutro processo
        data = load(data_path, data) or data

    # A CAIXINHA TAMBÉM NÃO PODE CAIR SOBRE O ROSTO — mesma regra da legenda,
    # mesma medição (`caption_safe.py` — Haar frontal, `caixa_bate_no_rosto`),
    # aplicada à testa em vez do queixo. Faltava esta chamada: a função já
    # existia no arquivo desde antes, sem nunca ser invocada — um projeto
    # real saiu com a caixinha em cima do rosto porque a posição de fábrica
    # (`topoPadrao`) nunca foi checada contra o vídeo, e menos ainda contra
    # a câmera dinâmica (`zoomAuto`/`zoomCuts`) que aperta o enquadramento
    # ao longo do corte. `start`/`end` escopam a medição para a JANELA em
    # que a caixinha aparece, não o vídeo inteiro. Valor de `top` posto à
    # mão vence a medição, como em toda regra desta família.
    qb = data.get("questionBox") or {}
    if (data.get("elements") or {}).get("caixinha") and qb.get("pergunta") and "top" not in qb:
        print("  checando se a caixinha bate no rosto…")
        progress.step(edit, detail="checando a caixinha contra o rosto")
        run([sys.executable, str(SKILL / "helpers" / "caption_safe.py"), str(edit),
             "--caixinha", "--aplicar"], allow_fail=True)
        data = load(data_path, data) or data

    # A HEADLINE TAMBÉM NÃO PODE CAIR SOBRE O ROSTO — a terceira peça da mesma
    # regra (pedido do usuário, 14/10/2026: "ela só cuida da legenda e da
    # Caixinha; a headline nunca foi incluída"). A headline do gancho nasce no
    # alto do quadro, na faixa da testa de quem grava em plano médio, e nada
    # a checava. `caption_safe.py --headline` mede topo da cabeça E queixo só
    # na janela do gancho (0 → `hook.endSec`) e move `hook.top` para ACIMA da
    # cabeça (se couber abaixo da área segura do topo) ou ABAIXO do queixo (se
    # couber acima da legenda e do rodapé); sem lugar bom, AVISA em vez de
    # resolver em silêncio. Vem DEPOIS da legenda de propósito: o chão da
    # headline é o topo da legenda que a medição acabou de escrever.
    #
    # Fora da checagem: a Caixinha e a Notícia ligadas (as duas disputam a
    # mesma zona alta e têm arbitragem própria), e — dentro do helper — a
    # cartela de tela cheia com chapa (ela cobre o vídeo) e o gancho sob tela
    # dividida (a altura é a do layout). `hook.top`/`hook.dy` postos à mão
    # vencem: o helper ainda mede e avisa, mas não sobrescreve.
    hk = data.get("hook") or {}
    els = data.get("elements") or {}
    if (hk.get("enabled") and (hk.get("lines") or hk.get("text"))
            and not els.get("caixinha") and not els.get("noticia")):
        print("  checando se a headline bate no rosto…")
        progress.step(edit, detail="checando a headline contra o rosto")
        run([sys.executable, str(SKILL / "helpers" / "caption_safe.py"), str(edit),
             "--headline", "--aplicar"], allow_fail=True)
        data = load(data_path, data) or data

    if data.get("captions", {}).get("style") == "stacked":
        cues = pub / "caption-cues.json"
        # a MESMA origem das legendas — o mapeado, se existir. Duas origens
        # diferentes aqui fariam a pilha e a legenda discordarem palavra a
        # palavra, e o defeito só apareceria assistindo.
        transcript = edit / "transcripts" / "cut_mapped.json"
        if not transcript.exists():
            transcript = edit / "transcripts" / "cut.json"
        if not cues.exists():
            if not transcript.exists():
                sys.exit(f"o empilhado precisa da transcrição do corte em {transcript}")
            print("  preparando as deixas do empilhado…")
            progress.step(edit, detail="preparando as deixas do empilhado")
            cmd = [sys.executable, str(SKILL / "helpers" / "caption_style.py"),
                   "--transcript", str(transcript), "-o", str(cues)]
            # A escolha mora no DADO (Regra 11), não numa decisão aqui dentro.
            if (data.get("captions") or {}).get("alwaysOutline"):
                cmd.append("--always-outline")
            run(cmd)
        compose += ["--cues", str(cues)]

    if data.get("captions", {}).get("style") == "editorial":
        cues = pub / "caption-editorial.json"
        transcript = edit / "transcripts" / "cut_mapped.json"
        if not transcript.exists():
            transcript = edit / "transcripts" / "cut.json"
        if not cues.exists():
            if not transcript.exists():
                sys.exit(f"o editorial precisa da transcrição do corte em {transcript}")
            print("  preparando os papéis do editorial…")
            progress.step(edit, detail="preparando os papéis do editorial")
            run([sys.executable, str(SKILL / "helpers" / "caption_style_editorial.py"),
                 "--transcript", str(transcript), "-o", str(cues)])
        compose += ["--cues", str(cues)]

    if data.get("captions", {}).get("style") == "dinamico":
        cues = pub / "caption-dinamico.json"
        transcript = edit / "transcripts" / "cut_mapped.json"
        if not transcript.exists():
            transcript = edit / "transcripts" / "cut.json"
        if not cues.exists():
            if not transcript.exists():
                sys.exit(f"o dinâmico precisa da transcrição do corte em {transcript}")
            print("  preparando as deixas do dinâmico…")
            progress.step(edit, detail="preparando as deixas do dinâmico")
            run([sys.executable, str(SKILL / "helpers" / "caption_style_dinamico.py"),
                 "--transcript", str(transcript), "-o", str(cues)])
        compose += ["--cues", str(cues)]
    if args.end:
        compose += ["--end", str(args.end)]
    run(compose)

    # Sobra de uma amostra interrompida: dois HTML de entrada na raiz o `check`
    # recusa (`multiple_root_compositions`) — e com razão, o runtime poderia
    # tocar o áudio dos dois.
    (proj / "amostra.html").unlink(missing_ok=True)
    progress.step(edit, detail="conferindo a composição")
    print("  verificando…")
    r = run(HF + ["check"], cwd=proj, quiet=True, allow_fail=True)
    out = r.stdout or ""
    if "0 error(s)" not in out:
        # `content_overlap` entre as linhas da headline é falso positivo
        # conhecido: com entrelinha apertada (1.02–1.06, que é justamente o que
        # faz a headline ler como bloco) as CAIXAS de linha se encostam, embora
        # os glifos não. Conferido no render — o cartão sai correto. Tolerado
        # nominalmente, e só ele: qualquer outro erro continua barrando.
        hard = [l for l in out.splitlines()
                if "✗" in l and not ("content_overlap" in l and "hl-line" in l)]
        if hard:
            print(out[-3000:])
            sys.exit("o check encontrou erros — corrigir antes de renderizar")
        print("  (sobreposição nominal entre as linhas da headline — "
              "conferida no render, sai correta)")

    html = (proj / "index.html").read_text()
    total = amostra.duracao(html)
    state0 = load(edit / "state.json", {})
    # Sem amostra por padrão (pedido do usuário, 2026-10-14): ela caía no
    # meio/fim do corte e não mostrava headline + legenda. Só com --amostra.
    quer_amostra = args.amostra is not None
    if quer_amostra and not args.completo:
        fazer_amostra(edit, proj, cut, data, html, total, args.amostra)
        return

    progress.step(edit, pct=15, detail="renderizando quadro a quadro — é o passo longo")
    print("  renderizando…")
    render(HF + ["render"], cwd=proj)
    renders = sorted((proj / "renders").glob("*.mp4"), key=lambda p: p.stat().st_mtime)
    if not renders:
        sys.exit("o render não produziu arquivo")

    final = edit / "final.mp4"
    progress.step(edit, pct=92, detail="normalizando a loudness da entrega")
    deliver(renders[-1], final, float(data.get("velocidade") or 1.0))

    amostra_st = load(edit / "state.json", {}).get("amostra")
    if isinstance(amostra_st, dict):
        amostra_st["status"] = "aprovada"
    gravar_estado(edit, data, {
        "finalVideo": "final.mp4",
        "message": f"Fase 2 pronta — legenda {data.get('captions', {}).get('style', 'karaoke')}",
        **({"amostra": amostra_st} if isinstance(amostra_st, dict) else {}),
    })
    (edit / "preview_amostra.json").unlink(missing_ok=True)

    size = final.stat().st_size / 1e6
    print(f"\n  entregue: {final}  ({size:.1f} MB)")
    progress.done(edit, "Fase 2 pronta — o editor já mostra o resultado")
    print("  o editor já mostra na aba Fase 2")


def gravar_estado(edit: Path, data: dict, extra: dict) -> None:
    """O state.json depois de um render da Fase 2 — amostra ou completo."""
    state = load(edit / "state.json", {})
    state.update({
        "phase": 2,
        "captions": "hyperframes/captions.json",
        "editData": "hyperframes/edit-data.json",
    })
    state.update(extra)
    # A ESCOLHA VAI PARA O state.json ANTES DE SER APAGADA.
    # Apagar sem guardar deixava o render seguinte CEGO: o `apply_style_pick`
    # não achava nada, e tudo que só existia no pick — o texto da headline, por
    # exemplo — sumia sem aviso. O state.json é o registro do que está no disco
    # e é de onde o editor relê, então é o lugar certo.
    # E o registro sai do `edit-data.json`, NÃO do pick.
    #
    # O pick é opcional: o estilo pode ter vindo direto do edit-data (agente
    # escrevendo, projeto reaproveitado, correção à mão). Guardando só o pick,
    # esses casos deixavam `state.style` intocado — e o editor abria a caixa do
    # TEXTO DA HEADLINE VAZIA com a frase queimada no vídeo, oferecendo apagar
    # o que ele nem sabia que existia. O edit-data é o que foi renderizado, e é
    # por isso que ele é a fonte deste registro.
    pick = load(edit / "preview_style.json") or {}
    hook = data.get("hook") or {}
    linhas = [l for l in (hook.get("lines") or []) if str(l).strip()]
    # REGISTRO COMPLETO, e que não esquece. O editor reabre o projeto com
    # ESTE registro por cima de tudo; chave ausente aqui era preenchida pelo
    # gosto da última vez (~/.avelin/estilo.json) e aparecia como "1
    # alteração" num projeto que ninguém tocou — um clique em "Enviar"
    # refazia o vídeo com escolhas que ele nunca teve. Por isso: parte do
    # registro anterior, aplica a escolha nova (se houver) e por fim o que o
    # edit-data diz que foi de fato renderizado. Render sem escolha nova
    # (agente rodando à mão) mantém as posições arrastadas em vez de zerá-las.
    prev = state.get("style") or {}
    rec = dict(prev)
    for k in ("edit", "headline", "headlineText", "captions", "accent", "capColor",
              "textColor", "fontMain", "fontAccent", "capFont", "capDy", "hookDx",
              "hookDy", "hookScale", "elements", "cta", "ganchoEfeito",
              "explicativoOpcoes", "estiloSalvo"):
        if k in pick:
            rec[k] = pick[k]
    cap = data.get("captions") or {}
    cta = data.get("cta") or {}
    rec.update({
        "edit": data.get("editStyle") or rec.get("edit"),
        "headline": hook.get("style") or rec.get("headline"),
        # reunidas pela BARRA, que é a mesma quebra que o usuário digita —
        # o texto volta para a caixa exatamente como ele o escreveria
        "headlineText": " / ".join(linhas) or rec.get("headlineText", ""),
        "captions": cap.get("style") or rec.get("captions"),
        "accent": data.get("accent") or rec.get("accent"),
        "capColor": cap.get("color") or rec.get("capColor"),
        "elements": data.get("elements") or rec.get("elements") or {},
        "ganchoEfeito": (data.get("ganchoEfeito") or {}).get("tipo") or "",
        "estiloSalvo": data.get("estiloSalvo"),
        # o @ fica como a aba o mandou ("" = o do brand.json), senão a
        # comparação acusaria mudança a cada reabertura
        "cta": {"modelo": cta.get("modelo") or "",
                "arroba": ((rec.get("cta") or {}).get("arroba") or "") if cta.get("modelo") else ""},
    })
    for k in ("capDy", "hookDx", "hookDy"):
        rec.setdefault(k, 0)
    rec.setdefault("hookScale", 1)
    if hook.get("fontMain"):
        rec["fontMain"] = hook["fontMain"]
    if hook.get("fontAccent"):
        rec["fontAccent"] = hook["fontAccent"]
    if hook.get("color"):
        rec["textColor"] = hook["color"]
    if cap.get("fontMain"):
        rec["capFont"] = cap["fontMain"]
    state["style"] = rec
    state["awaitingStyle"] = False
    (edit / "state.json").write_text(json.dumps(state, ensure_ascii=False, indent=2))
    (edit / "preview_style.json").unlink(missing_ok=True)


def _mmss(t: float) -> str:
    return f"{int(t // 60)}:{t % 60:04.1f}"


def fazer_amostra(edit: Path, proj: Path, cut: Path, data: dict, html: str,
                  total: float, pedido: str | None) -> None:
    """Renderiza só a janela e a costura sobre o corte, na mesma posição."""
    if pedido and pedido != "auto":
        S, E = (float(x) for x in pedido.split("-"))
        motivo = "janela pedida"
    else:
        S, E, motivo = amostra.escolher_janela(html, total)
    S, E = amostra.alinhar(S, E, float(data.get("fps") or amostra.fps_de(html)))
    print(f"  amostra {_mmss(S)}–{_mmss(E)} ({E - S:.1f}s de {total:.1f}s) — {motivo}")
    (proj / "amostra.html").write_text(amostra.gerar_html(html, S, E))
    saida = proj / "renders" / "amostra.mp4"
    saida.unlink(missing_ok=True)
    progress.step(edit, pct=15, detail=f"renderizando a amostra ({E - S:.0f}s)")
    try:
        render(HF + ["render", "-c", "amostra.html", "-o", str(saida.relative_to(proj))], cwd=proj)
    finally:
        # só existe durante o render: deixado na raiz, reprova o `check` seguinte
        (proj / "amostra.html").unlink(missing_ok=True)
    if not saida.exists():
        sys.exit("o render da amostra não produziu arquivo")
    progress.step(edit, pct=85, detail="costurando a amostra no corte")
    costurado = edit / "amostra.mp4"
    tmp = edit / "amostra.tmp.mp4"
    amostra.costurar(cut, saida, S, E, tmp)
    tmp.replace(costurado)

    gravar_estado(edit, data, {
        "amostra": {"video": "amostra.mp4", "inicio": round(S, 3), "fim": round(E, 3),
                    "motivo": motivo, "status": "aguardando"},
        "message": f"Amostra da Fase 2 pronta ({_mmss(S)}–{_mmss(E)}) — "
                   f"aprove para renderizar o vídeo inteiro",
    })
    print(f"\n  amostra: {costurado}  (Fase 2 entre {_mmss(S)} e {_mmss(E)}; fora disso, o corte)")
    progress.done(edit, "Amostra pronta — aprove para renderizar o vídeo inteiro")


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise                      # já reportado por run()/sys.exit com mensagem
    except BaseException as exc:   # inclui Ctrl-C: cancelar também é um fim
        if _EDIT:
            progress.fail(_EDIT, f"{type(exc).__name__}: {exc}"[:300])
        raise
