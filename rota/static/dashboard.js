"use strict";

/* ==========================================================================
   Rota — painel de despacho
   Atualiza a cada 4 s. Em vez de reescrever o HTML a cada ciclo, cada lista
   reaproveita os elementos que já existem (chave = id): assim dá para animar
   só o que mudou (número que sobe, linha que entra, item que troca de lugar).
   ========================================================================== */

const INTERVALO = 4000;
const LIMITE_LINHAS = 200;
const LIMITE_URGENTES = 7;
const EASE_OUT = "cubic-bezier(0.23, 1, 0.32, 1)";
const EASE_IN_OUT = "cubic-bezier(0.645, 0.045, 0.355, 1)";
const MOVIMENTO = window.matchMedia("(prefers-reduced-motion: reduce)");

const ROTULOS_STATUS = { NO_PRAZO: "No prazo", EM_RISCO: "Em risco", ATRASADO: "Atrasado", ENTREGUE: "Entregue" };

// mais urgente primeiro; é a ordem dos cartões, da rosca e da legenda
const SITUACOES = [
  ["ATRASADO", "Atrasados", "passaram da hora limite", "i-atrasado"],
  ["EM_RISCO", "Em risco", "perto da hora limite", "i-risco"],
  ["NO_PRAZO", "No prazo", "dentro do combinado", "i-prazo"],
  ["ENTREGUE", "Entregues", "concluídos", "i-entregue"],
];

// tipo do alerta -> [texto para pessoas, tom da faixa]
const ROTULOS_ALERTA = {
  PEDIDO_EM_RISCO: ["Pedido em risco", "risco"],
  PEDIDO_ATRASADO: ["Pedido atrasado", "atraso"],
  PEDIDO_AGUARDANDO_ENTREGADOR: ["Aguardando entregador", "risco"],
  PEDIDO_DESPACHADO: ["Pedido despachado", "ok"],
  PEDIDO_REDESPACHADO: ["Pedido redespachado", "info"],
  PEDIDO_RECALCULADO: ["Limite recalculado", "info"],
  TRANSITO_ATUALIZADO: ["Trânsito atualizado", "info"],
  NOTIFICACAO_NAO_VINCULADA: ["Notificação sem restaurante", "atraso"],
};

const estado = {
  filtro: "",
  busca: "",
  pedidos: [],
  metricas: {},
  ultimoAlertaSeq: 0,
  pausado: false,
  emCiclo: false,
  timer: 0,
  conectado: null,
  servicos: new Map(),       // nome -> ok (para avisar quando um nó cai ou volta)
  topologia: "",             // nomes dos nós desenhados; muda -> redesenha
  processadas: null,         // mensagens processadas no ciclo anterior (fluxo no diagrama)
  primeiraTabela: true,
  transicaoTabela: false,
};

/* ------------------------------------------------------------------ utilidades */

const $ = (sel, raiz = document) => raiz.querySelector(sel);
const $$ = (sel, raiz = document) => [...raiz.querySelectorAll(sel)];
const semMovimento = () => MOVIMENTO.matches || document.hidden;

// tudo que vem da API (descrição de notificação, nomes etc.) pode conter texto arbitrário:
// nunca interpolar direto em innerHTML sem escapar.
function esc(valor) {
  return String(valor ?? "").replace(/[&<>"']/g, (c) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
  ));
}

async function getJSON(caminho) {
  const r = await fetch(caminho, { cache: "no-store" });
  if (!r.ok) throw new Error(`${caminho} -> HTTP ${r.status}`);
  return r.json();
}

function icone(id) {
  return `<svg class="icone" viewBox="0 0 24 24" aria-hidden="true"><use href="#${id}"/></svg>`;
}

function badge(status) {
  return `<span class="badge badge-${esc(status)}">${esc(ROTULOS_STATUS[status] || status)}</span>`;
}

function horaCurta(iso) {
  if (!iso) return "—";
  const m = /T(\d{2}:\d{2})/.exec(iso);
  return m ? m[1] : iso;
}

// 2026-09-21T11:32:00-03:00 -> ["21/09/2026", "11:32"]
function dataEHora(iso) {
  const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}:\d{2})/.exec(iso || "");
  return m ? [`${m[3]}/${m[2]}/${m[1]}`, m[4]] : [String(iso ?? "—"), ""];
}

// ped_81da0fb3f0a647609de89212a405dc86 -> ped_81da0f…
function idCurto(id) {
  const s = String(id ?? "");
  const m = /^([a-z]+_)([0-9a-f]{12,})$/i.exec(s);
  return m ? `${m[1]}${m[2].slice(0, 6)}…` : s;
}

function iniciais(nome) {
  const partes = String(nome ?? "").trim().split(/\s+/).filter(Boolean);
  if (!partes.length) return "?";
  return (partes[0][0] + (partes.length > 1 ? partes[partes.length - 1][0] : "")).toUpperCase();
}

// cor estável por pessoa (o mesmo nome sempre ganha o mesmo tom)
function matiz(texto) {
  let h = 0;
  for (const c of String(texto)) h = (h * 31 + c.codePointAt(0)) % 360;
  return h;
}

const normalizar = (s) => String(s ?? "").normalize("NFD").replace(/[̀-ͯ]/g, "").toLowerCase();

// realça o termo buscado; escapa cada pedaço separadamente
function marcar(texto) {
  const s = String(texto ?? "");
  const termo = estado.busca.trim().toLowerCase();
  if (!termo) return esc(s);
  const baixo = s.toLowerCase();
  let saida = "";
  let i = 0;
  for (let j = baixo.indexOf(termo); j !== -1; j = baixo.indexOf(termo, i)) {
    saida += esc(s.slice(i, j)) + `<mark>${esc(s.slice(j, j + termo.length))}</mark>`;
    i = j + termo.length;
  }
  return saida + esc(s.slice(i));
}

const formatarInteiro = (n) => Math.round(n).toLocaleString("pt-BR");

function animar(el, quadros, opcoes) {
  if (!el || semMovimento() || !el.animate) return null;
  return el.animate(quadros, opcoes);
}

// número que "corre" do valor antigo até o novo
function animarNumero(el, valor, formatar = formatarInteiro) {
  if (!el) return;
  if (typeof valor !== "number" || !Number.isFinite(valor)) {
    el.textContent = "—";
    el._valor = null;
    return;
  }
  const de = el._valor;
  if (de === valor) return;
  el._valor = valor;
  cancelAnimationFrame(el._quadro);
  if (de == null || semMovimento()) {
    el.textContent = formatar(valor);
    return;
  }
  const inicio = performance.now();
  const duracao = 700;
  const passo = (agora) => {
    const t = Math.min(1, (agora - inicio) / duracao);
    const e = 1 - Math.pow(1 - t, 3);
    el.textContent = formatar(de + (valor - de) * e);
    if (t < 1) el._quadro = requestAnimationFrame(passo);
  };
  el._quadro = requestAnimationFrame(passo);
  animar(el, [{ transform: "translateY(-3px)", opacity: 0.45 }, { transform: "none", opacity: 1 }],
    { duration: 450, easing: EASE_OUT });
}

// posiciona sem transição (primeira vez), depois reativa
function semTransicao(el, aplicar) {
  el.style.transition = "none";
  aplicar();
  el.getBoundingClientRect();
  el.style.transition = "";
}

/*
 * Reconcilia uma lista com os itens novos, reaproveitando elementos pela chave.
 * - item que troca de posição desliza até o lugar novo (técnica FLIP);
 * - item novo entra com fade + leve subida;
 * - item que sumiu é removido.
 */
function reconciliar(lista, itens, { chave, criar, atualizar, flip = true, entrada = true, vazio = "" }) {
  const existentes = new Map();
  for (const n of lista.children) if (n.dataset.chave) existentes.set(n.dataset.chave, n);

  const animarFlip = flip && !semMovimento() && existentes.size > 0;
  const antes = new Map();
  if (animarFlip) existentes.forEach((n, k) => antes.set(k, n.getBoundingClientRect()));

  const novos = [];
  const nos = itens.map((item, i) => {
    const k = String(chave(item));
    let n = existentes.get(k);
    if (n) {
      existentes.delete(k);
      atualizar(n, item, false);
    } else {
      n = criar(item);
      n.dataset.chave = k;
      atualizar(n, item, true);
      novos.push([n, i]);
    }
    return n;
  });

  existentes.forEach((n) => n.remove());
  for (const n of [...lista.children]) if (!n.dataset.chave) n.remove();
  nos.forEach((n, i) => {
    if (lista.children[i] !== n) lista.insertBefore(n, lista.children[i] || null);
  });
  if (!nos.length && vazio) lista.innerHTML = vazio;

  if (animarFlip) {
    for (const n of nos) {
      const a = antes.get(n.dataset.chave);
      if (!a) continue;
      const b = n.getBoundingClientRect();
      const dx = a.left - b.left;
      const dy = a.top - b.top;
      if (Math.abs(dx) + Math.abs(dy) > 1) {
        n.animate([{ transform: `translate(${dx}px, ${dy}px)` }, { transform: "none" }],
          { duration: 480, easing: EASE_IN_OUT });
      }
    }
  }

  if (entrada && !semMovimento()) {
    novos.forEach(([n, i]) => n.animate(
      [{ opacity: 0, transform: "translateY(10px) scale(0.985)" }, { opacity: 1, transform: "none" }],
      { duration: 420, easing: EASE_OUT, delay: Math.min(i, 12) * 32, fill: "backwards" },
    ));
  }
  return novos.length;
}

/* ------------------------------------------------------------------ avisos flutuantes */

const TOM_TOAST = { erro: "ATRASADO", ok: "ENTREGUE", info: "NO_PRAZO", aviso: "EM_RISCO" };

function toast({ tom = "info", icone: ic = "i-alertas", titulo, texto = "", duracao = 5500 }) {
  const caixa = $("#toasts");
  const el = document.createElement("div");
  el.className = `toast tom-${TOM_TOAST[tom] || "NO_PRAZO"}`;
  el.setAttribute("role", "status");
  el.style.setProperty("--duracao", `${duracao}ms`);
  el.innerHTML = `
    <span class="bolha">${icone(ic)}</span>
    <span><b class="toast-titulo">${esc(titulo)}</b><span class="toast-texto">${esc(texto)}</span></span>
    <button class="toast-fechar" type="button" aria-label="Fechar aviso">${icone("i-fechar")}</button>
    <span class="toast-tempo"></span>`;

  const fechar = () => {
    if (el._fechando) return;
    el._fechando = true;
    clearTimeout(el._timer);
    if (semMovimento()) { el.remove(); return; }
    el.classList.add("saindo");
    el.addEventListener("animationend", () => el.remove(), { once: true });
    setTimeout(() => el.remove(), 400);    // garantia, caso a animação não termine
  };
  $(".toast-fechar", el).addEventListener("click", fechar);
  el._timer = setTimeout(fechar, duracao);

  caixa.appendChild(el);
  const visiveis = $$(".toast:not(.saindo)", caixa);
  if (visiveis.length > 4) visiveis[0].querySelector(".toast-fechar").click();
}

/* ------------------------------------------------------------------ status no topo */

function definirStatus(tipo, texto) {
  const caixa = $("#status");
  const span = $("#status-texto");
  caixa.className = `status ${tipo}`;
  $("#status-ponto").className = `ponto ${tipo === "ok" ? "ok" : tipo === "carregando" ? "" : "erro"}`;
  if (span.textContent !== texto) {
    span.textContent = texto;
    animar(span, [{ opacity: 0, transform: "translateY(4px)" }, { opacity: 1, transform: "none" }],
      { duration: 260, easing: EASE_OUT });
  }
}

async function verificarSaude() {
  try {
    await getJSON("/health");
    if (estado.conectado === false) {
      toast({ tom: "ok", icone: "i-entregue", titulo: "Conexão restabelecida", texto: "O painel voltou a receber dados." });
    }
    estado.conectado = true;
    return true;
  } catch {
    if (estado.conectado !== false) {
      toast({ tom: "erro", icone: "i-atrasado", titulo: "Sem conexão com o servidor",
        texto: "Vamos tentar de novo a cada 4 segundos." });
    }
    estado.conectado = false;
    definirStatus("erro", "Sem conexão com o servidor");
    return false;
  }
}

/* ------------------------------------------------------------------ cartões (KPIs) */

function montarKpis() {
  const caixa = $("#kpis");
  caixa.innerHTML = SITUACOES.map(([chave, rotulo, nota, ic], i) => `
    <button type="button" class="kpi kpi-${chave} tom-${chave} revelar" style="--i:${i + 1}"
            data-status="${chave}" title="Mostrar só: ${esc(rotulo.toLowerCase())}">
      <span class="kpi-texto">
        <span class="kpi-rotulo">${esc(rotulo)}</span>
        <span class="kpi-valor">—</span>
        <span class="kpi-nota">${esc(nota)}</span>
      </span>
      <span class="bolha">${icone(ic)}</span>
      <span class="kpi-faixa"></span>
    </button>`).join("");

  for (const kpi of $$(".kpi", caixa)) {
    kpi.addEventListener("pointermove", (e) => {
      const r = kpi.getBoundingClientRect();
      kpi.style.setProperty("--mx", `${e.clientX - r.left}px`);
      kpi.style.setProperty("--my", `${e.clientY - r.top}px`);
    });
    kpi.addEventListener("click", () => {
      const status = kpi.dataset.status;
      definirFiltro(estado.filtro === status ? "" : status);
      $("#pedidos").scrollIntoView({ behavior: semMovimento() ? "auto" : "smooth", block: "start" });
    });
  }
}

function atualizarKpis(contagens, total) {
  for (const kpi of $$("#kpis .kpi")) {
    const chave = kpi.dataset.status;
    const n = contagens[chave] || 0;
    animarNumero($(".kpi-valor", kpi), n);
    kpi.classList.toggle("tem", n > 0);
    kpi.classList.toggle("selecionado", estado.filtro === chave);
    kpi.style.setProperty("--proporcao", total ? (n / total).toFixed(4) : 0);
  }
}

/* ------------------------------------------------------------------ rosca + legenda */

const R_ROSCA = 15.9155; // circunferência = 100, então o traço é direto em porcentagem

function montarRosca() {
  const caixa = $("#donut");
  const segs = SITUACOES.map(([chave]) => `
    <circle class="donut-seg tom-${chave}" data-status="${chave}" cx="21" cy="21" r="${R_ROSCA}"
            fill="none" stroke-width="5" style="stroke-dasharray:0 100;stroke-dashoffset:0"/>`).join("");
  caixa.innerHTML = `
    <svg class="donut" viewBox="0 0 42 42" role="img" aria-label="pedidos por situação">
      <circle class="donut-fundo" cx="21" cy="21" r="${R_ROSCA}" fill="none" stroke-width="5"/>
      <g transform="rotate(-90 21 21)">${segs}</g>
    </svg>
    <div class="donut-centro"><b>—</b><span>pedidos</span></div>`;

  const linhas = SITUACOES.map(([chave, rotulo]) => `
    <li class="tom-${chave} interativo" data-status="${chave}">
      <span class="marca-cor"></span><span>${esc(rotulo)}</span><b data-k="${chave}">—</b><span class="unidade">pedidos</span>
    </li>`);
  linhas.push(`
    <li class="divisor tom-EM_RISCO"><span class="marca-cor"></span><span>Aguardando entregador</span>
      <b data-k="aguardando">—</b><span class="unidade">pedidos</span></li>
    <li class="tom-NEUTRO"><span class="marca-cor"></span><span>Fila de ingestão</span>
      <b data-k="fila">—</b><span class="unidade">notificações</span></li>
    <li class="tom-NEUTRO"><span class="marca-cor"></span><span>Trânsito</span>
      <b data-k="transito">—</b><span class="unidade">versão</span></li>`);
  $("#situacao").innerHTML = linhas.join("");

  // passar o mouse num pedaço (ou na legenda) destaca a situação; clicar filtra a tabela
  const alvos = [...$$(".donut-seg", caixa), ...$$("#situacao li.interativo")];
  for (const el of alvos) {
    el.addEventListener("pointerenter", () => focarRosca(el.dataset.status));
    el.addEventListener("pointerleave", () => focarRosca(null));
    el.addEventListener("click", () => {
      definirFiltro(el.dataset.status);
      $("#pedidos").scrollIntoView({ behavior: semMovimento() ? "auto" : "smooth", block: "start" });
    });
  }
}

let focoRosca = null;
let contagensRosca = { total: 0 };

function focarRosca(chave) {
  focoRosca = chave;
  const caixa = $("#donut");
  if (chave) {
    caixa.dataset.foco = chave;
    caixa.style.setProperty("--cor-foco", `var(--${{ ATRASADO: "atrasado", EM_RISCO: "em-risco", NO_PRAZO: "no-prazo", ENTREGUE: "entregue" }[chave]})`);
  } else {
    delete caixa.dataset.foco;
  }
  $$(".donut-seg", caixa).forEach((s) => s.classList.toggle("foco", s.dataset.status === chave));
  $$("#situacao li.interativo").forEach((li) => li.classList.toggle("foco", li.dataset.status === chave));
  desenharCentroRosca();
}

function desenharCentroRosca() {
  const b = $("#donut .donut-centro b");
  const rotulo = $("#donut .donut-centro span");
  if (focoRosca) {
    const n = contagensRosca[focoRosca] || 0;
    const pct = contagensRosca.total ? Math.round((n / contagensRosca.total) * 100) : 0;
    b._valor = n;
    b.textContent = formatarInteiro(n);
    rotulo.textContent = `${ROTULOS_STATUS[focoRosca].toLowerCase()} · ${pct}%`;
  } else {
    animarNumero(b, contagensRosca.total);
    rotulo.textContent = "pedidos";
  }
}

function atualizarRosca(contagens, total, metricas) {
  contagensRosca = { ...contagens, total };
  let acumulado = 0;
  for (const seg of $$("#donut .donut-seg")) {
    const pct = total ? (contagens[seg.dataset.status] / total) * 100 : 0;
    const traco = pct > 1 ? pct - 0.7 : pct;   // pequena folga entre os pedaços
    seg.style.strokeDasharray = `${traco.toFixed(3)} ${(100 - traco).toFixed(3)}`;
    seg.style.strokeDashoffset = (-acumulado).toFixed(3);
    acumulado += pct;
  }
  desenharCentroRosca();

  for (const [chave] of SITUACOES) animarNumero($(`#situacao b[data-k="${chave}"]`), contagens[chave]);
  animarNumero($('#situacao b[data-k="aguardando"]'), metricas.pedidos_aguardando_entregador);
  animarNumero($('#situacao b[data-k="fila"]'), metricas.fila_ingestao);
  animarNumero($('#situacao b[data-k="transito"]'), metricas.transito_versao, (n) => `v${Math.round(n)}`);
}

/* ------------------------------------------------------------------ próximos limites */

function atualizarUrgentes(pedidos) {
  const abertos = pedidos.filter((p) => p.status !== "ENTREGUE");
  animarNumero($("#contador-urgentes"), abertos.length);
  reconciliar($("#lista-urgentes"), abertos.slice(0, LIMITE_URGENTES), {
    chave: (p) => p.pedido_id,
    criar: () => document.createElement("li"),
    atualizar: (li, p) => {
      const entregador = p.entregador_responsavel_id
        ? esc(p.entregador_responsavel_id)
        : `<span class="sem-entregador">aguardando entregador</span>`;
      const pilula = p.status === "ATRASADO" ? "Atrasado" : `${p.minutos_restantes} min`;
      const html = `
        <span class="bolha">${icone("i-pacote")}</span>
        <span class="urgente-texto">
          <span class="urgente-titulo">${esc(p.numero_pedido)}<small>${esc(p.plataforma)}</small></span>
          <span class="urgente-meta">${esc(p.restaurante_id)} · limite às ${esc(horaCurta(p.hora_limite_entrega))} · ${entregador}</span>
        </span>
        <span class="pilula">${esc(pilula)}</span>`;
      li.className = `urgente tom-${p.status}`;
      if (li._html !== html) { li.innerHTML = html; li._html = html; }
    },
    vazio: `<li class="vazio">Nenhum pedido em aberto.</li>`,
  });
}

/* ------------------------------------------------------------------ abas, busca e tabela */

function moverIndicadorAbas(imediato = false) {
  const ativa = $(".aba.ativa");
  const ind = $(".abas-indicador");
  if (!ativa || !ind) return;
  const aplicar = () => {
    ind.style.width = `${ativa.offsetWidth}px`;
    ind.style.height = `${ativa.offsetHeight}px`;
    ind.style.transform = `translate(${ativa.offsetLeft}px, ${ativa.offsetTop}px)`;
  };
  imediato ? semTransicao(ind, aplicar) : aplicar();
}

function definirFiltro(status) {
  estado.filtro = status;
  for (const aba of $$(".aba")) {
    const ativa = aba.dataset.status === status;
    aba.classList.toggle("ativa", ativa);
    aba.setAttribute("aria-selected", String(ativa));
  }
  moverIndicadorAbas();
  $$("#kpis .kpi").forEach((k) => k.classList.toggle("selecionado", k.dataset.status === status));
  estado.transicaoTabela = true;
  renderTabela();
}

function filtrarPedidos() {
  const termo = normalizar(estado.busca.trim());
  return estado.pedidos.filter((p) => {
    if (estado.filtro && p.status !== estado.filtro) return false;
    if (!termo) return true;
    return [p.numero_pedido, p.restaurante_id, p.entregador_responsavel_id, p.plataforma, p.pedido_id]
      .some((v) => normalizar(v).includes(termo));
  });
}

function renderTabela() {
  const filtrados = filtrarPedidos();
  const tbody = $("#tabela-pedidos tbody");
  const visiveis = filtrados.slice(0, LIMITE_LINHAS);

  // entrada animada: na troca de filtro (escalonada) ou para poucas linhas novas; numa
  // rajada de carga, centenas de linhas piscando só atrapalham
  const chavesAtuais = new Set($$("tr[data-chave]", tbody).map((tr) => tr.dataset.chave));
  const quantasNovas = visiveis.filter((p) => !chavesAtuais.has(p.pedido_id)).length;
  const entrada = estado.transicaoTabela || (!estado.primeiraTabela && quantasNovas <= 30);

  reconciliar(tbody, visiveis, {
    chave: (p) => p.pedido_id,
    flip: false,
    entrada,
    criar: () => document.createElement("tr"),
    atualizar: (tr, p, novo) => {
      const assinatura = [p.status, p.entregador_responsavel_id, p.minutos_restantes, p.hora_limite_entrega, estado.busca].join("|");
      if (tr._assinatura === assinatura) return;
      const mudouStatus = !novo && tr._status && tr._status !== p.status;
      tr._assinatura = assinatura;
      tr._status = p.status;
      const semRestante = p.status === "ENTREGUE" || p.status === "ATRASADO";
      const restam = semRestante
        ? `<span class="restam-vazio">—</span>`
        : `<span class="${p.status === "EM_RISCO" ? "restam-risco" : ""}">${esc(p.minutos_restantes)} min</span>`;
      const entregador = p.entregador_responsavel_id
        ? marcar(p.entregador_responsavel_id)
        : `<span class="sem-entregador">aguardando</span>`;
      tr.className = `linha-${p.status}`;
      tr.innerHTML = `
        <td><div class="pedido-id">
          <span class="pedido-numero">${marcar(p.numero_pedido)}</span>
          <span class="pedido-plataforma">${marcar(p.plataforma)}</span>
        </div></td>
        <td>${marcar(p.restaurante_id)}</td>
        <td>${entregador}</td>
        <td class="num">${esc(horaCurta(p.hora_limite_entrega))}</td>
        <td class="num">${restam}</td>
        <td>${badge(p.status)}</td>`;
      if (mudouStatus && !semMovimento()) {
        tr.classList.add("brilho");
        clearTimeout(tr._brilho);
        tr._brilho = setTimeout(() => tr.classList.remove("brilho"), 1700);
      }
    },
    vazio: `<tr><td colspan="6" class="vazio">${estado.busca ? "Nenhum pedido encontrado para essa busca." : "Nenhum pedido nesse filtro."}</td></tr>`,
  });

  estado.primeiraTabela = false;
  estado.transicaoTabela = false;

  let rodape = "";
  if (estado.busca.trim()) rodape = `${formatarInteiro(filtrados.length)} pedido(s) encontrados para “${estado.busca.trim()}”.`;
  if (filtrados.length > LIMITE_LINHAS) {
    rodape = `Mostrando os ${LIMITE_LINHAS} primeiros de ${formatarInteiro(filtrados.length)} pedidos, ordenados pela hora limite.`;
  }
  $("#rodape-tabela").textContent = rodape;
}

async function atualizarPedidos() {
  const { pedidos } = await getJSON("/api/v1/pedidos?limite=1000");
  estado.pedidos = pedidos;

  const contagens = { NO_PRAZO: 0, EM_RISCO: 0, ATRASADO: 0, ENTREGUE: 0 };
  for (const p of pedidos) contagens[p.status] = (contagens[p.status] || 0) + 1;
  const total = pedidos.length;

  atualizarKpis(contagens, total);
  atualizarRosca(contagens, total, estado.metricas);
  atualizarUrgentes(pedidos);
  for (const el of $$(".aba-n")) animarNumero(el, el.dataset.n ? contagens[el.dataset.n] || 0 : total);
  renderTabela();
}

/* ------------------------------------------------------------------ arquitetura ao vivo */

const NO_L = 168;   // largura de cada nó no diagrama
const NO_A = 50;    // altura
const PASSO = 64;   // distância vertical entre nós
const TOPO = 30;    // espaço para o título das colunas
const COLUNAS = { entrada: 8, gateway: 238, broker: 467, servico: 830 };
const CLUSTER = { x: 456, largura: 190 };
const ORDEM_SERVICOS = ["pedidos", "frota"];   // pedidos em cima: o fluxo lê de cima para baixo

function tipoNo(nome) {
  if (nome.startsWith("gateway")) return "gateway";
  if (nome.startsWith("rabbitmq")) return "broker";
  return "servico";
}

function papelNo(s) {
  if (s.nome === "nginx") return "balanceador";
  if (!s.ok) return "fora do ar";
  const tipo = tipoNo(s.nome);
  if (tipo === "gateway") return s.papel.includes("respondeu") ? "atendeu esta consulta" : "réplica sem estado";
  if (tipo === "broker") return "nó do cluster";
  if (s.nome === "pedidos") return "pedidos e trânsito";
  if (s.nome === "frota") return "entregadores e despacho";
  return s.papel;
}

function curva(x1, y1, x2, y2) {
  const dx = (x2 - x1) / 2;
  return `M${x1} ${y1} C${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`;
}

function montarTopologia(servicos) {
  const grupos = { gateway: [], broker: [], servico: [] };
  for (const s of servicos) grupos[tipoNo(s.nome)].push(s.nome);
  const ordem = (n) => (ORDEM_SERVICOS.includes(n) ? ORDEM_SERVICOS.indexOf(n) : 99);
  grupos.servico.sort((a, b) => ordem(a) - ordem(b) || a.localeCompare(b));
  const maior = Math.max(1, grupos.gateway.length, grupos.broker.length, grupos.servico.length);
  const altura = TOPO + maior * PASSO + 12;
  const meio = TOPO + (maior * PASSO) / 2;
  const posicoes = {};

  const coluna = (nomes, x) => nomes.forEach((nome, i) => {
    const y = meio - (nomes.length * PASSO) / 2 + i * PASSO + (PASSO - NO_A) / 2;
    posicoes[nome] = { x, y };
  });
  coluna(["nginx"], COLUNAS.entrada);
  coluna(grupos.gateway, COLUNAS.gateway);
  coluna(grupos.broker, COLUNAS.broker);
  coluna(grupos.servico, COLUNAS.servico);

  const temCluster = grupos.broker.length > 0;
  const topoCluster = meio - (grupos.broker.length * PASSO) / 2 - 4;
  const alturaCluster = grupos.broker.length * PASSO + 8;
  // as ligações entram e saem do cluster na altura do nó do outro lado (linhas quase retas)
  const naBorda = (y) => Math.min(topoCluster + alturaCluster - 18, Math.max(topoCluster + 18, y));
  const saidaCluster = (y) => ({ x: CLUSTER.x + CLUSTER.largura, y: naBorda(y) });

  const arestas = [];
  const nginx = posicoes.nginx;
  for (const g of grupos.gateway) {
    const p = posicoes[g];
    const y = p.y + NO_A / 2;
    arestas.push({ id: `nginx>${g}`, de: "nginx", para: g, d: curva(nginx.x + NO_L, nginx.y + NO_A / 2, p.x, y) });
    if (temCluster) {
      arestas.push({ id: `${g}>broker`, de: g, para: "broker", d: curva(p.x + NO_L, y, CLUSTER.x, naBorda(y)) });
    }
  }
  for (const s of grupos.servico) {
    const p = posicoes[s];
    const y = p.y + NO_A / 2;
    const ini = saidaCluster(y);
    arestas.push({ id: `broker>${s}`, de: "broker", para: s, d: curva(ini.x, ini.y, p.x, y) });
  }

  const svgArestas = arestas.map((a) => `
    <g class="ligacao" data-aresta="${esc(a.id)}" data-de="${esc(a.de)}" data-para="${esc(a.para)}">
      <path class="aresta" d="${a.d}"/>
      <path class="aresta-fluxo lento" d="${a.d}"/>
    </g>`).join("");

  const nos = ["nginx", ...grupos.gateway, ...grupos.broker, ...grupos.servico].map((nome) => {
    const { x, y } = posicoes[nome];
    const ic = nome === "nginx" ? "i-balanca" : tipoNo(nome) === "broker" ? "i-fila" : "i-servidor";
    return `
    <g class="no" data-no="${esc(nome)}">
      <rect class="no-anel" x="${x}" y="${y}" width="${NO_L}" height="${NO_A}" rx="12"/>
      <rect class="no-caixa" x="${x}" y="${y}" width="${NO_L}" height="${NO_A}" rx="12"/>
      <circle class="no-icone-fundo" cx="${x + 25}" cy="${y + NO_A / 2}" r="15"/>
      <use class="no-icone" href="#${ic}" x="${x + 16}" y="${y + NO_A / 2 - 9}" width="18" height="18"/>
      <text class="no-nome" x="${x + 48}" y="${y + 22}">${esc(nome)}</text>
      <text class="no-papel" x="${x + 48}" y="${y + 37}">—</text>
    </g>`;
  }).join("");

  // rótulos das filas no caminho broker -> consumidor
  const filasPorServico = { pedidos: "pedidos.notificacoes", frota: "frota.pedidos" };
  const rotulos = grupos.servico.filter((s) => filasPorServico[s] && temCluster).map((s) => {
    const p = posicoes[s];
    const ini = saidaCluster(p.y + NO_A / 2);
    const cx = (ini.x + p.x) / 2;
    const cy = (ini.y + p.y + NO_A / 2) / 2;
    return `
    <g class="rotulo-fila" data-fila="${filasPorServico[s]}" data-cx="${cx}" data-cy="${cy}">
      <rect x="${cx - 60}" y="${cy - 11}" width="120" height="22" rx="11"/>
      <text x="${cx}" y="${cy + 4}" text-anchor="middle">${filasPorServico[s]}</text>
    </g>`;
  }).join("");

  const titulos = [
    [COLUNAS.entrada, "Entrada"], [COLUNAS.gateway, "Gateways"],
    ...(temCluster ? [[CLUSTER.x + 8, "RabbitMQ · filas quorum"]] : []), [COLUNAS.servico, "Serviços"],
  ].map(([x, t]) => `<text class="topo-coluna" x="${x}" y="14">${esc(t)}</text>`).join("");

  $("#topologia").innerHTML = `
    <svg viewBox="0 0 1000 ${altura}" role="img" aria-label="diagrama dos nós do sistema e do estado de cada um">
      ${titulos}
      ${temCluster ? `<rect class="topo-cluster" x="${CLUSTER.x}" y="${topoCluster}" width="${CLUSTER.largura}" height="${alturaCluster}" rx="16"/>` : ""}
      ${svgArestas}
      ${nos}
      ${rotulos}
    </svg>`;

  // entrada do diagrama: arestas se desenham, nós aparecem em sequência
  if (!semMovimento()) {
    $$("#topologia .aresta").forEach((p, i) => {
      const comp = p.getTotalLength();
      p.animate([{ strokeDasharray: `${comp}`, strokeDashoffset: comp }, { strokeDasharray: `${comp}`, strokeDashoffset: 0 }],
        { duration: 900, delay: 200 + i * 60, easing: EASE_IN_OUT, fill: "backwards" });
    });
    $$("#topologia .aresta-fluxo").forEach((p) => p.animate([{ opacity: 0 }, { opacity: 1 }],
      { duration: 500, delay: 900, fill: "backwards" }));
    $$("#topologia .no").forEach((g, i) => g.animate(
      [{ opacity: 0, transform: "translateY(8px)" }, { opacity: 1, transform: "none" }],
      { duration: 500, delay: i * 70, easing: EASE_OUT, fill: "backwards" },
    ));
  }
}

function avisarMudancaNo(nome, ok) {
  const tipo = tipoNo(nome);
  if (!ok) {
    const texto = tipo === "gateway" ? "O balanceador manda tudo para a outra réplica."
      : tipo === "broker" ? "As filas quorum seguem com a maioria dos nós."
      : "As mensagens ficam guardadas na fila até ele voltar.";
    toast({ tom: "erro", icone: "i-atrasado", titulo: `${nome} fora do ar`, texto, duracao: 7000 });
  } else {
    const texto = tipo === "gateway" ? "A réplica voltou a receber requisições."
      : tipo === "broker" ? "O nó reentrou no cluster."
      : "Recuperou o estado do disco e voltou a consumir a fila.";
    toast({ tom: "ok", icone: "i-entregue", titulo: `${nome} voltou`, texto, duracao: 7000 });
  }
}

function atualizarArquitetura(m) {
  const secao = $("#arquitetura");
  if (!m.servicos) return [];        // single-node: o painel continua escondido
  if (secao.hidden) {
    secao.hidden = false;
    $('.nav-item[href="#arquitetura"]').hidden = false;
    moverIndicadorNav(true);
  }

  const servicos = [{ nome: "nginx", papel: "balanceador", ok: true }, ...m.servicos]
    .sort((a, b) => (a.nome === "nginx" ? -1 : b.nome === "nginx" ? 1 : a.nome.localeCompare(b.nome)));
  const chave = servicos.map((s) => s.nome).join(",");
  if (chave !== estado.topologia) {
    montarTopologia(servicos.filter((s) => s.nome !== "nginx"));
    estado.topologia = chave;
  }

  const ok = Object.fromEntries(servicos.map((s) => [s.nome, s.ok]));
  const brokers = servicos.filter((s) => tipoNo(s.nome) === "broker" && s.nome !== "nginx");
  const brokerOk = brokers.length ? brokers.filter((s) => s.ok).length > brokers.length / 2 : true;
  ok.broker = brokerOk;

  for (const s of servicos) {
    const g = $(`#topologia .no[data-no="${CSS.escape(s.nome)}"]`);
    if (!g) continue;
    g.classList.toggle("fora", !s.ok);
    $(".no-papel", g).textContent = papelNo(s);
    const antes = estado.servicos.get(s.nome);
    if (antes !== undefined && antes !== s.ok) {
      avisarMudancaNo(s.nome, s.ok);
      if (s.ok) {
        g.classList.remove("voltou");
        g.getBoundingClientRect();
        g.classList.add("voltou");
      }
    }
    estado.servicos.set(s.nome, s.ok);
  }

  // fluxo: rápido quando os consumidores estão processando, lento quando parado
  const proc = {
    pedidos: m.detalhes?.pedidos?.mensagens_processadas,
    frota: m.detalhes?.frota?.mensagens_processadas,
  };
  const ant = estado.processadas || {};
  const ativo = (nome) => typeof proc[nome] === "number" && typeof ant[nome] === "number" && proc[nome] > ant[nome];
  estado.processadas = proc;
  const entradaAtiva = ativo("pedidos");

  for (const g of $$("#topologia .ligacao")) {
    const de = g.dataset.de;
    const para = g.dataset.para;
    const viva = (ok[de] ?? true) && (ok[para] ?? true);
    const rapido = para === "pedidos" || para === "frota" ? ativo(para) : entradaAtiva;
    $(".aresta", g).classList.toggle("quebrada", !viva);
    const fluxo = $(".aresta-fluxo", g);
    fluxo.classList.toggle("parado", !viva);
    fluxo.classList.toggle("lento", viva && !rapido);
  }

  const filas = m.filas || {};
  for (const r of $$("#topologia .rotulo-fila")) {
    const n = filas[r.dataset.fila];
    const texto = `${r.dataset.fila} · ${n == null ? "—" : formatarInteiro(n)}`;
    const t = $("text", r);
    if (t.textContent !== texto) t.textContent = texto;
    r.classList.toggle("acumulando", (n || 0) > 0);
    const largura = Math.min(182, Math.max(110, texto.length * ((n || 0) > 0 ? 6.5 : 6.1) + 18));
    const rect = $("rect", r);
    rect.setAttribute("x", Number(r.dataset.cx) - largura / 2);
    rect.setAttribute("width", largura);
  }

  const fora = m.servicos.filter((s) => !s.ok).map((s) => s.nome);
  const naFila = Object.entries(filas).filter(([nome]) => nome !== "rota.mortas").reduce((t, [, n]) => t + (n || 0), 0);
  $("#arquitetura-resumo").textContent = fora.length
    ? `${m.servicos.length - fora.length} de ${m.servicos.length} nós no ar · ${fora.join(", ")} fora · ${formatarInteiro(naFila)} mensagens esperando nas filas`
    : `${m.servicos.length} de ${m.servicos.length} nós no ar · ${formatarInteiro(naFila)} mensagens nas filas`;

  const maximo = Math.max(50, ...Object.values(filas).map((n) => n || 0));
  reconciliar($("#lista-filas"), Object.entries(filas), {
    chave: ([nome]) => nome,
    flip: false,
    entrada: false,
    criar: () => {
      const li = document.createElement("li");
      li.innerHTML = `${icone("i-fila")}<span class="fila-nome"></span><b>—</b><span class="fila-barra"><span></span></span>`;
      return li;
    },
    atualizar: (li, [nome, n]) => {
      li.className = `fila${nome === "rota.mortas" && n > 0 ? " morta" : n >= 10 && nome !== "rota.mortas" ? " cheia" : ""}`;
      $(".fila-nome", li).textContent = nome;
      li.title = `${nome}: ${n ?? "—"} mensagem(ns) prontas`;
      animarNumero($("b", li), n);
      $(".fila-barra > span", li).style.transform = `scaleX(${n ? Math.max(0.03, n / maximo) : 0})`;
    },
  });

  return fora;
}

async function atualizarMetricas() {
  // métricas primeiro e sozinhas: com um serviço fora, o diagrama ainda mostra quem caiu
  const m = await getJSON("/api/v1/metricas");
  estado.metricas = m;
  const [data, hora] = dataEHora(m.agora);
  const relogio = $("#relogio");
  const html = `${icone("i-risco")} Hoje: <b>${esc(data)}</b> · <b>${esc(hora)}</b> <span>(hora do sistema)</span>`;
  if (relogio._html !== html) { relogio.innerHTML = html; relogio._html = html; }
  const fora = atualizarArquitetura(m) || [];
  if (fora.length) definirStatus("degradado", `Degradado: ${fora.join(", ")} sem resposta`);
  else definirStatus("ok", "Operacional");
}

/* ------------------------------------------------------------------ entregadores */

async function atualizarEntregadores() {
  const { entregadores } = await getJSON("/api/v1/entregadores");
  const ordenados = [...entregadores].sort((a, b) => b.pedidos_em_aberto - a.pedidos_em_aberto
    || String(a.nome).localeCompare(String(b.nome)));
  animarNumero($("#contador-entregadores"), ordenados.length);

  reconciliar($("#lista-entregadores"), ordenados, {
    chave: (e) => e.entregador_id,
    criar: () => {
      const li = document.createElement("li");
      li.className = "entregador";
      li.innerHTML = `
        <span class="avatar" aria-hidden="true"></span>
        <span class="entregador-nome"></span>
        <span class="contagem"></span>
        <span class="barra" role="img"><span></span></span>`;
      return li;
    },
    atualizar: (li, e, novo) => {
      const cap = Number(e.capacidade) || 1;
      const uso = Number(e.pedidos_em_aberto) || 0;
      const proporcao = Math.min(1, uso / cap);
      const avatar = $(".avatar", li);
      if (novo) {
        avatar.textContent = iniciais(e.nome);
        avatar.style.setProperty("--matiz", matiz(e.nome));
        $(".entregador-nome", li).innerHTML = `${esc(e.nome)}<small>${esc(e.veiculo)}</small>`;
      }
      $(".contagem", li).textContent = `${uso}/${cap}`;
      const barra = $(".barra", li);
      barra.classList.toggle("cheia", proporcao >= 1);
      barra.setAttribute("aria-label", `${uso} de ${cap} pedidos`);
      const preencher = () => { barra.firstElementChild.style.transform = `scaleX(${proporcao})`; };
      // na criação, deixa o navegador pintar a barra vazia antes, para ela "encher"
      novo ? requestAnimationFrame(() => requestAnimationFrame(preencher)) : preencher();
    },
    vazio: `<li class="vazio">Nenhum entregador cadastrado.</li>`,
  });
}

/* ------------------------------------------------------------------ alertas */

function detalheAlerta(a) {
  if (a.tipo === "PEDIDO_REDESPACHADO") return `${a.de ?? "?"} → ${a.para ?? "?"}`;
  if (a.tipo === "TRANSITO_ATUALIZADO") return `v${a.versao ?? "?"} · ${a.tipo_janela ?? ""}${a.motivo ? " · " + a.motivo : ""}`;
  if (a.tipo === "PEDIDO_DESPACHADO") return `${idCurto(a.pedido_id)} → ${a.entregador_id ?? ""}`;
  return a.numero_pedido || idCurto(a.pedido_id) || idCurto(a.notificacao_id);
}

async function atualizarAlertas() {
  const dados = await getJSON(`/api/v1/alertas?apos=${estado.ultimoAlertaSeq}&limite=50`);
  if (!dados.alertas.length) return;
  estado.ultimoAlertaSeq = dados.ultimo_seq;

  const lista = $("#lista-alertas");
  const vazio = $(".vazio", lista);
  if (vazio) vazio.remove();

  const novos = dados.alertas.slice().reverse().map((a) => {
    const [rotulo, tom] = ROTULOS_ALERTA[a.tipo] || [a.tipo, "info"];
    const li = document.createElement("li");
    li.className = `tom-${tom} novo`;
    li.innerHTML = `
      <span class="alerta-tipo">${esc(rotulo)}</span>
      <span class="alerta-detalhe">${esc(detalheAlerta(a))}</span>
      <span class="alerta-quando">${esc(horaCurta(a.em))}</span>`;
    setTimeout(() => li.classList.remove("novo"), 1900);
    return li;
  });
  lista.prepend(...novos);

  novos.slice(0, 8).forEach((li, i) => animar(li,
    [{ opacity: 0, transform: "translateX(-12px)" }, { opacity: 1, transform: "none" }],
    { duration: 380, delay: i * 45, easing: EASE_OUT, fill: "backwards" }));

  // mantém a lista enxuta na tela
  $$("li", lista).slice(30).forEach((el) => el.remove());
}

/* ------------------------------------------------------------------ auditoria */

async function rodarAuditoria() {
  const botao = $("#btn-auditoria");
  const caixa = $("#resultado-auditoria");
  botao.disabled = true;
  botao.innerHTML = `<span class="giro" aria-hidden="true"></span><span class="botao-texto">Conferindo…</span>`;
  caixa.setAttribute("aria-busy", "true");
  try {
    const a = await getJSON("/api/v1/auditoria");
    if (a.ok) {
      const linhas = [
        ["Pedidos", formatarInteiro(a.pedidos ?? 0)],
        ["Em aberto", formatarInteiro(a.pedidos_em_aberto ?? 0)],
        ["Aguardando entregador", formatarInteiro(a.pedidos_aguardando_entregador ?? 0)],
        ["Trânsito", `v${a.transito_versao}`],
        ["Recálculo sequencial", a.oraculo_executado ? "conferido" : "não executado"],
        ...(a.verificacao_cruzada === undefined ? []
          : [["Pedidos × Frota", a.verificacao_cruzada ? "conferido" : "não executado (havia mensagens em trânsito)"]]),
      ];
      caixa.innerHTML = `
        <span class="selo ok">
          <svg viewBox="0 0 24 24" aria-hidden="true"><circle class="circulo" pathLength="1" cx="12" cy="12" r="9"/><path class="traco" pathLength="1" d="M8 12.5l2.7 2.7L16 9.5"/></svg>
          Tudo certo
        </span>
        <dl class="grade-audit">${linhas.map(([dt, dd], i) =>
          `<dt style="--i:${i}">${esc(dt)}</dt><dd style="--i:${i}">${esc(dd)}</dd>`).join("")}</dl>`;
      toast({ tom: "ok", icone: "i-auditoria", titulo: "Auditoria sem violações",
        texto: a.verificacao_cruzada ? "Pedidos e Frota concordam sobre cada pedido." : "Invariantes de cada serviço conferidas." });
    } else {
      caixa.innerHTML = `<span class="selo erro">✗ ${esc(a.total_violacoes)} violação(ões)</span>`
        + `<ul>${a.violacoes.map((v) => `<li>${esc(v)}</li>`).join("")}</ul>`;
      toast({ tom: "erro", icone: "i-atrasado", titulo: "A auditoria encontrou violações", texto: "Veja a lista no painel Auditoria." });
    }
  } catch {
    caixa.textContent = "Não foi possível consultar a auditoria. Confira a conexão e tente de novo.";
  } finally {
    caixa.removeAttribute("aria-busy");
    botao.disabled = false;
    botao.innerHTML = `<span class="botao-texto">Rodar auditoria</span>`;
  }
}

/* ------------------------------------------------------------------ ciclo de atualização */

function animarCiclo() {
  const barra = $("#ciclo");
  barra.getAnimations().forEach((a) => a.cancel());
  if (estado.pausado || semMovimento()) { barra.style.opacity = "0"; return; }
  barra.style.opacity = "";
  barra.animate([{ transform: "scaleX(0)" }, { transform: "scaleX(1)" }], { duration: INTERVALO, easing: "linear" });
}

async function ciclo() {
  if (estado.emCiclo) return;
  estado.emCiclo = true;
  try {
    if (!(await verificarSaude())) return;
    // cada parte é independente: no modo distribuído um serviço fora não congela as outras
    for (const parte of [atualizarMetricas, atualizarPedidos, atualizarEntregadores, atualizarAlertas]) {
      try {
        await parte();
      } catch (e) {
        console.error("falha ao atualizar o painel:", e);
      }
    }
  } finally {
    estado.emCiclo = false;
  }
}

function agendar() {
  clearTimeout(estado.timer);
  if (estado.pausado) return;
  animarCiclo();
  estado.timer = setTimeout(async () => { await ciclo(); agendar(); }, INTERVALO);
}

function alternarPausa() {
  estado.pausado = !estado.pausado;
  const botao = $("#btn-pausa");
  botao.setAttribute("aria-pressed", String(estado.pausado));
  $("use", botao).setAttribute("href", estado.pausado ? "#i-play" : "#i-pausa");
  $(".botao-icone-texto", botao).textContent = estado.pausado ? "Pausado" : "Ao vivo";
  botao.title = estado.pausado ? "Retomar a atualização (P)" : "Pausar a atualização (P)";
  if (estado.pausado) {
    animarCiclo();
    clearTimeout(estado.timer);
  } else {
    ciclo().then(agendar);
  }
}

/* ------------------------------------------------------------------ tema claro/escuro */

function aplicarTema(tema) {
  document.documentElement.dataset.tema = tema;
  $("#btn-tema use").setAttribute("href", tema === "escuro" ? "#i-sol" : "#i-lua");
  try { localStorage.setItem("rota-tema", tema); } catch { /* navegador sem armazenamento */ }
}

function trocarTema() {
  const novo = document.documentElement.dataset.tema === "escuro" ? "claro" : "escuro";
  if (!document.startViewTransition || semMovimento()) { aplicarTema(novo); return; }
  // um círculo que se abre a partir do botão
  const r = $("#btn-tema").getBoundingClientRect();
  const x = r.left + r.width / 2;
  const y = r.top + r.height / 2;
  const raio = Math.hypot(Math.max(x, innerWidth - x), Math.max(y, innerHeight - y));
  const transicao = document.startViewTransition(() => aplicarTema(novo));
  transicao.ready.then(() => {
    document.documentElement.animate(
      { clipPath: [`circle(0px at ${x}px ${y}px)`, `circle(${raio}px at ${x}px ${y}px)`] },
      { duration: 600, easing: EASE_IN_OUT, pseudoElement: "::view-transition-new(root)" },
    );
  }).catch(() => {});
}

/* ------------------------------------------------------------------ menu lateral */

function moverIndicadorNav(imediato = false) {
  const ativo = $(".nav-item.ativo");
  const ind = $(".nav-indicador");
  if (!ativo || !ind) return;
  const aplicar = () => { ind.style.transform = `translateY(${ativo.offsetTop}px)`; };
  imediato ? semTransicao(ind, aplicar) : aplicar();
}

// destaca a seção que está na tela
function espionarSecoes() {
  const itens = () => $$(".nav-item").filter((a) => !a.hidden);
  const marcarItem = (alvo) => {
    $$(".nav-item").forEach((a) => a.classList.toggle("ativo", a === alvo));
    moverIndicadorNav();
  };

  $$(".nav-item").forEach((a) => a.addEventListener("click", () => marcarItem(a)));

  // a seção atual é a última cujo topo já passou de 35% da altura da janela
  let agendado = false;
  const atualizar = () => {
    agendado = false;
    const lista = itens();
    let atual = lista[0];
    for (const a of lista) {
      const el = document.querySelector(a.getAttribute("href"));
      if (el && el.getBoundingClientRect().top <= window.innerHeight * 0.35) atual = a;
    }
    if (atual && !atual.classList.contains("ativo")) marcarItem(atual);
  };
  window.addEventListener("scroll", () => {
    if (!agendado) { agendado = true; requestAnimationFrame(atualizar); }
  }, { passive: true });
}

/* ------------------------------------------------------------------ interações */

// onda que sai do ponto clicado nos botões
document.addEventListener("pointerdown", (e) => {
  const botao = e.target instanceof Element ? e.target.closest(".botao") : null;
  if (!botao || botao.disabled || semMovimento()) return;
  const r = botao.getBoundingClientRect();
  const onda = document.createElement("span");
  onda.className = "onda";
  onda.style.left = `${e.clientX - r.left}px`;
  onda.style.top = `${e.clientY - r.top}px`;
  botao.appendChild(onda);
  onda.animate([{ transform: "scale(0)", opacity: 0.35 }, { transform: "scale(22)", opacity: 0 }],
    { duration: 650, easing: EASE_OUT }).finished.then(() => onda.remove(), () => onda.remove());
});

$$(".aba").forEach((aba) => aba.addEventListener("click", () => definirFiltro(aba.dataset.status)));

let esperaBusca = 0;
$("#busca").addEventListener("input", (e) => {
  clearTimeout(esperaBusca);
  esperaBusca = setTimeout(() => {
    estado.busca = e.target.value;
    estado.transicaoTabela = true;
    renderTabela();
  }, 120);
});

$("#btn-auditoria").addEventListener("click", rodarAuditoria);
$("#btn-pausa").addEventListener("click", alternarPausa);
$("#btn-tema").addEventListener("click", trocarTema);

// atalhos: / busca · Esc limpa · T tema · P pausa
document.addEventListener("keydown", (e) => {
  const alvo = e.target instanceof Element ? e.target : null;
  const digitando = alvo?.closest("input, textarea, select, [contenteditable]");
  if (e.key === "Escape" && alvo?.id === "busca") {
    e.target.value = "";
    estado.busca = "";
    estado.transicaoTabela = true;
    renderTabela();
    e.target.blur();
    return;
  }
  if (digitando || e.ctrlKey || e.metaKey || e.altKey) return;
  if (e.key === "/") {
    e.preventDefault();
    $("#busca").focus();
  } else if (e.key === "t" || e.key === "T") {
    trocarTema();
  } else if (e.key === "p" || e.key === "P") {
    alternarPausa();
  }
});

window.addEventListener("resize", () => { moverIndicadorAbas(true); moverIndicadorNav(true); });

/* ------------------------------------------------------------------ início */

(function iniciar() {
  let tema = "claro";
  try { tema = localStorage.getItem("rota-tema") || "claro"; } catch { /* sem armazenamento */ }
  const pedido = new URLSearchParams(location.search).get("tema");   // ?tema=escuro, útil no projetor
  if (pedido === "claro" || pedido === "escuro") tema = pedido;
  aplicarTema(tema);
  montarKpis();
  montarRosca();
  espionarSecoes();
  moverIndicadorAbas(true);
  moverIndicadorNav(true);
  definirStatus("carregando", "conectando…");
  ciclo().then(agendar);
})();
