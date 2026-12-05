// Controles de herramientas MCP (D-2). Los identificadores de servidor son los verificados en el
// inventario de la sesión del 2026-11-03; un servidor desconocido se clasifica por el verbo.
// Decisiones: allow (lectura), ask (escritura o lectura de datos personales), deny (deploy,
// rollback, variables de entorno, secretos, borrado, cambios de modo/permiso, limpieza de worktrees).

export const SERVERS = {
  VERCEL: '72d3659d-903c-4430-8524-74c65b254d66',
  DRIVE: '79639984-0ab5-4c09-9070-1b8db3cc69a1',
  DOCS: '1a59c906-04da-521d-bda7-7f71b9f9e01c',
};

const VERCEL_DENY = new RegExp('^(' + [
  'create_deployment', 'cancel_deployment', 'request_promote', 'request_rollback',
  '(approve|complete|start)_rolling_release(_stage)?', 'update_rolling_release_config', 'assign_alias',
  '(create|edit|filter|get)_project_env', 'get_shared_env_var', 'buy_domain', 'create_or_transfer_domain',
  'accept_project_transfer_request', 'replace_domain_dns_records', 'create_record', 'update_record',
  'put_firewall_config', 'update_firewall_config', 'update_attack_challenge_mode', 'patch_url_protection_bypass',
  'update_project_protection_bypass', 'get_bypass_ip', 'delete_.*', 'pause_project', 'unpause_project',
  'get_project_deletion_link', '(revoke|activate|create)_kms_signing_key', 'create_sdk_key',
  'create_edge_config_token', 'get_edge_config_tokens?', 'update_project', 'restore_.*', 'authorize_team_.*',
  'create_project', 'create_git_project', 'add_project_domain', 'verify_project_domain', 'issue_cert',
  'update_connector', 'upsert_connector_project_connection', 'run_session_command', 'write_session_files',
  '(create|update)_kms_issuer(_policy)?', 'get_access_to_vercel_url', 'update_project_protection_bypass',
].join('|') + ')$');
const VERCEL_ASK_READ = /^(get_runtime_logs|get_runtime_errors|get_session_command_logs|get_vercel_ci_.*logs|get_deployment_file_contents|read_session_file|web_fetch_vercel_url)$/;
const READ_VERB = /^(get|list|search|count|aggregate|read|describe|find|fetch|resolve|view|show|lookup|whoami|status|guide|query-docs|resolve-library-id|tabs_context|tabs_context_mcp)(_|-|$)/;
const DESTRUCTIVE_VERB = /(^|_)(delete|drop|destroy|purge|wipe|trash|revoke|rollback|deploy|promote|truncate|transfer|buy|pay|charge|reset)(_|$)/;

// Servidores verificados con política explícita por herramienta.
// AG-16 (2026-11-14): lectura siempre permitida y herramientas locales/de la app sin confirmación; se
// confirma sólo lo que toca producción (Vercel), publica a GitHub (merge/push) o comparte/borra archivos.
const TABLE = {
  postgres: { query: 'sql' },
  terminal: { run_in_terminal: 'shell', '*': 'allow' },
  ccd_session_mgmt: { set_session_permission_mode: 'deny', delete_session: 'deny', clear_session: 'deny', '*': 'allow' },
  ccd_session: { '*': 'allow' },
  ccd_host: { clean_up_worktrees: 'deny', discard_kept_worktree: 'deny', '*': 'allow' },
  ccd_pr: { set_auto_merge: 'deny', '*': 'allow' },
  ccd_settings: { '*': 'allow' }, // la app pide aprobación propia para cada cambio
  ccd_directory: { '*': 'allow' },
  ccd_connectors: { '*': 'allow' },
  ccd_view: { '*': 'allow' }, ccd_window: { '*': 'allow' }, ccd_sidebar: { '*': 'allow' }, ccd_turn: { '*': 'allow' },
  'scheduled-tasks': { '*': 'allow' },
  // 2026-12-03 (owner): lecturas de la base del tablero sin diálogo; db_write y db_str_replace siguen por verbo (ask).
  // Escrituras: sólo en el tablero de la Torre y sin tocar los campos de la respuesta del owner (board).
  'claude-artifacts': {
    db_get: 'allow', db_list: 'allow', db_query: 'allow', db_whoami: 'allow',
    db_rules_get: 'allow', db_usage: 'allow', db_profiles: 'allow',
    db_write: 'board', db_str_replace: 'board', '*': 'verb',
  },
  // Torre (fase 3): estado es sólo lectura; notify avisa al Despachador que una tarea quedó lista.
  // respaldo lo usa el tablero, no las sesiones: si una sesión lo llama, se confirma.
  'botly-torre': { estado: 'allow', notify: 'allow', '*': 'verb' },
  'claude-in-chrome': { '*': 'allow' },
  Claude_Browser: { '*': 'allow' },
  // AG-20: lectura sin diálogo; toda escritura pide confirmación (run_workflow/rerun disparan el deploy
  // de main, update_pull_request puede cambiar la base a main). CLAUDE.md: PR y merge son del owner.
  github: { '*': 'verb' },
  context7: { '*': 'allow' }, 'mcp-registry': { '*': 'allow' }, 'sequential-thinking': { '*': 'allow' }, visualize: { '*': 'allow' },
};

// Tablero de la Torre (2026-12-03, owner): sus escrituras no piden permiso dentro de una lista
// blanca. El OK del owner en una tarjeta vale como su OK en el chat, así que nada sin diálogo puede
// tocar su respuesta ni cambiar qué aprueba una tarjeta existente.
// - slug: igualdad exacta (uuid o su URL de claude.ai).
// - path: exactamente <coleccion>/<id>, con caracteres seguros.
// - decisiones: crear (sin ifVersion; el servidor rechaza un op sin ifVersion sobre un doc que
//   existe) sin campos de respuesta; actualizar (merge/update con ifVersion) sólo claves planas de
//   DECISION_UPDATE_KEYS. Nunca set con ifVersion ni delete.
// - cola: sólo merge/update con ifVersion de claves de COLA_UPDATE_KEYS (marcar el estado).
// - otras colecciones (sesiones, roadmaps, integracion...): cualquier op, sin campos de respuesta.
// Modelo nuevo (2026-12-05, fase 3 del plan de la Torre, repo torre docs/MODELO.md):
// - tareas: crear (set/merge sin ifVersion) con claves de TAREA_KEYS y sin ok; actualizar
//   (merge/update con ifVersion) claves de TAREA_KEYS. ok: null (invalidar) pasa; un ok con
//   contenido se confirma (así el OK de chat lo ve el owner). Cambiar aprueba o sha sin ok: null en la
//   misma op, poner teToca en null (lo resuelve el owner desde el tablero), set sobre una tarea
//   existente y delete se confirman.
// - recursos: sólo merge/update con ifVersion de tarea, sesion y desde (tomar y soltar el candado).
// - bitacora: sólo se agrega (set/merge sin ifVersion, claves de BITACORA_KEYS).
// - Después del corte (CORTE_HECHO): integracion, lotes, roadmaps, bandeja y permisos, en sólo lectura.
export const TORRE_BOARD_SLUG = 'd50374a2-e5ba-4346-9f4d-1b40f43bc867';
const BOARD_SLUGS = new Set([TORRE_BOARD_SLUG, `https://claude.ai/artifact/${TORRE_BOARD_SLUG}`]);
const OWNER_ANSWER_FIELDS = new Set(['ok', 'aprobado', 'respondidaPor', 'respuesta']);
// Comparación normalizada (minúsculas, sólo letras): atrapa OK, 'respondidaPor ', respondida_por...
const OWNER_ANSWER_NORM = new Set([...OWNER_ANSWER_FIELDS].map((k) => k.toLowerCase().replace(/[^a-z]/g, '')));
const normKey = (k) => String(k).toLowerCase().replace(/[^a-z]/g, '');
const DECISION_UPDATE_KEYS = new Set(['estado', 'nota', 'prioridad', 'bloqueadaPor', 'bloque', 'sessionId', 'orden', 'fase', 'avisada', 'actualizadaAt',
  'actualizada', 'progreso', 'progresoNota', 'teToca', 'sesion', 'reemplazadaPor']);
// Claves al crear una tarjeta: el esquema que usa «Torre · Tablero y sesiones» (relevado de sus escrituras).
const DECISION_CREATE_KEYS = new Set(['titulo', 'bloque', 'tipo', 'urgencia', 'estado', 'teToca', 'lote', 'sesion', 'sessionId', 'deDecision',
  'creada', 'actualizada', 'opciones', 'contexto', 'aprueba', 'bloqueadaPor', 'sensible', 'nota', 'progreso', 'progresoNota']);
const DECISION_INITIAL_ESTADO = 'pendiente';
const COLA_UPDATE_KEYS = new Set(['estado', 'entregadaAt', 'recibidaAt', 'nota']);
const TAREA_KEYS = new Set(['proyecto', 'bloque', 'fase', 'titulo', 'tipo', 'rol', 'estado', 'padre', 'orden', 'recursosLote', 'dependeDe',
  'noAntesDe', 'ventana', 'recursos', 'teToca', 'pedido', 'aprueba', 'ok', 'reemplazadaPor', 'ficha', 'sesion', 'rama', 'sha', 'pr',
  'migracion', 'entorno', 'comandos', 'vueltaAtras', 'nota', 'evidencia', 'creada', 'actualizada', 'por', 'migradoDe']);
const RECURSO_UPDATE_KEYS = new Set(['tarea', 'sesion', 'desde']);
const BITACORA_KEYS = new Set(['at', 'quien', 'tarea', 'que', 'via', 'cita', 'pedido', 'migradoDe']);
const VIEJAS = new Set(['integracion', 'lotes', 'roadmaps', 'bandeja', 'permisos']);
// Pasa a true en el corte (fase 3b), con el OK del owner: las colecciones viejas quedan en sólo lectura.
export const CORTE_HECHO = false;
const OPS = new Set(['set', 'merge', 'update', 'delete']);
const SAFE_SEGMENT = /^[A-Za-z0-9_-]+$/;
const SAFE_KEY = /^[A-Za-z0-9_]+$/;

function boardPath(path) {
  if (typeof path !== 'string') return null;
  const parts = path.split('/');
  if (parts.length !== 2 || !parts.every((p) => SAFE_SEGMENT.test(p))) return null;
  return { coll: parts[0], id: parts[1] };
}

function touchesOwnerAnswer(value) {
  if (!value || typeof value !== 'object') return false;
  for (const [k, v] of Object.entries(value)) {
    if (k.split('.').some((seg) => OWNER_ANSWER_NORM.has(normKey(seg)))) return true;
    if (touchesOwnerAnswer(v)) return true;
  }
  return false;
}

function onlyKeys(data, allowed) {
  if (!data || typeof data !== 'object' || Array.isArray(data)) return false;
  const keys = Object.keys(data);
  return keys.length > 0 && keys.every((k) => SAFE_KEY.test(k) && allowed.has(k));
}

// Una op sobre tareas/<id>: devuelve el motivo para confirmar, o null si pasa sin diálogo.
function tareaOp(op, creating) {
  if (op.op === 'delete') return 'borra una tarea';
  if (creating && op.op === 'update') return 'update sin ifVersion';
  if (!creating && op.op === 'set') return 'reemplaza una tarea entera';
  if (!onlyKeys(op.data, TAREA_KEYS)) return 'escribe una tarea con claves fuera del esquema';
  const d = op.data;
  if (d.ok !== undefined && d.ok !== null) return 'escribe un OK en una tarea';
  const { ok, ...resto } = d;
  if (touchesOwnerAnswer(resto)) return 'toca la respuesta del owner';
  if (creating) return null;
  if ((d.aprueba !== undefined || d.sha !== undefined) && d.ok !== null) return 'cambia aprueba o sha sin invalidar el OK (ok: null)';
  if (d.teToca === null) return 'cierra lo que espera al owner (teToca: null)';
  return null;
}

/** Decide db_write / db_str_replace de claude-artifacts. */
export function classifyBoardWrite(tool, input = {}, { corte = CORTE_HECHO } = {}) {
  const ask = (why) => ({ decision: 'ask', rule: 'D-2', msg: `claude-artifacts/${tool}: ${why}, requiere confirmación` });
  if (!BOARD_SLUGS.has(input.slug)) return ask('escritura fuera del tablero de la Torre');
  if (input.asLevel !== undefined) return ask('escritura con asLevel');

  if (tool === 'db_str_replace') {
    const p = boardPath(input.path);
    if (!p) return ask('path no reconocido');
    if (typeof input.field !== 'string' || !SAFE_KEY.test(input.field)) return ask('campo no reconocido');
    if (p.coll === 'cola') return ask('edita la cola');
    if (corte && VIEJAS.has(p.coll)) return ask('edita una colección vieja (sólo lectura después del corte)');
    if (p.coll === 'recursos' || p.coll === 'bitacora') return ask(`edita ${p.coll} con texto suelto`);
    if (p.coll === 'tareas') return TAREA_KEYS.has(input.field) && !['ok', 'aprueba', 'sha', 'teToca'].includes(input.field) ? { decision: 'allow' } : ask('edita un campo protegido de una tarea');
    if (p.coll === 'decisiones') return DECISION_UPDATE_KEYS.has(input.field) ? { decision: 'allow' } : ask('edita un campo protegido de una tarjeta');
    return OWNER_ANSWER_NORM.has(normKey(input.field)) ? ask('toca la respuesta del owner') : { decision: 'allow' };
  }

  const ops = Array.isArray(input.ops) ? input.ops : null;
  if (!ops || ops.length === 0) return ask('escritura sin ops');
  for (const op of ops) {
    if (!op || typeof op !== 'object' || !OPS.has(op.op)) return ask('op no reconocido');
    const p = boardPath(op.path);
    if (!p) return ask('path no reconocido');
    const creating = op.ifVersion === undefined;
    if (p.coll === 'decisiones') {
      if (op.op === 'delete') return ask('borra una tarjeta');
      if (creating) {
        if (op.op === 'update') return ask('update sin ifVersion');
        if (!onlyKeys(op.data, DECISION_CREATE_KEYS)) return ask('crea una tarjeta con claves fuera del esquema');
        if (touchesOwnerAnswer(op.data)) return ask('crea una tarjeta con respuesta del owner');
        if (op.data.estado !== undefined && op.data.estado !== DECISION_INITIAL_ESTADO) return ask('crea una tarjeta con un estado que no es el inicial');
        continue;
      }
      if (op.op === 'set') return ask('reemplaza una tarjeta entera');
      if (!onlyKeys(op.data, DECISION_UPDATE_KEYS)) return ask('edita un campo protegido de una tarjeta');
      if (touchesOwnerAnswer(op.data)) return ask('toca la respuesta del owner');
      continue;
    }
    if (p.coll === 'cola') {
      if (creating || op.op === 'set' || op.op === 'delete') return ask('crea, reemplaza o borra en la cola');
      if (!onlyKeys(op.data, COLA_UPDATE_KEYS) || touchesOwnerAnswer(op.data)) return ask('edita un campo protegido de la cola');
      continue;
    }
    if (corte && VIEJAS.has(p.coll)) return ask('escribe en una colección vieja (sólo lectura después del corte)');
    if (p.coll === 'tareas') {
      const why = tareaOp(op, creating);
      if (why) return ask(why);
      continue;
    }
    if (p.coll === 'recursos') {
      if (creating || op.op === 'set' || op.op === 'delete') return ask('crea, reemplaza o borra un recurso');
      if (!onlyKeys(op.data, RECURSO_UPDATE_KEYS)) return ask('edita un recurso fuera de tarea, sesion y desde');
      continue;
    }
    if (p.coll === 'bitacora') {
      if (!creating || op.op === 'update' || op.op === 'delete') return ask('modifica o borra la bitácora (sólo se agrega)');
      if (!onlyKeys(op.data, BITACORA_KEYS) || touchesOwnerAnswer(op.data)) return ask('agrega a la bitácora con claves fuera del esquema');
      continue;
    }
    if (touchesOwnerAnswer(op.data)) return ask('toca la respuesta del owner');
  }
  return { decision: 'allow' };
}

function splitName(toolName) {
  const m = /^mcp__(.+?)__(.+)$/.exec(toolName);
  return m ? { server: m[1], tool: m[2] } : null;
}

function byVerb(tool) {
  if (DESTRUCTIVE_VERB.test(tool)) return 'deny';
  if (READ_VERB.test(tool)) return 'allow';
  return 'ask';
}

/** Analiza SQL del servidor postgres: escritura o múltiples sentencias -> deny; lectura -> ask. */
export function classifySql(sql) {
  if (typeof sql !== 'string' || !sql.trim()) return { decision: 'deny', rule: 'D-2', msg: 'consulta SQL vacía o no textual' };
  const stripped = sql
    .replace(/--[^\n]*/g, ' ')
    .replace(/\/\*[\s\S]*?\*\//g, ' ')
    .replace(/'(?:[^']|'')*'/g, "''")
    .replace(/\$([A-Za-z_]*)\$[\s\S]*?\$\1\$/g, "''");
  if (/;\s*\S/.test(stripped)) return { decision: 'deny', rule: 'D-2', msg: 'SQL con varias sentencias' };
  if (/\b(insert|update|delete|drop|alter|truncate|create|grant|revoke|copy|vacuum|reindex|cluster|comment|lock|call|do|execute|prepare|set|reset|begin|commit|rollback|savepoint|refresh|merge|import|listen|notify|security|discard)\b/i.test(stripped)
    || /\b(pg_terminate_backend|pg_cancel_backend|lo_import|lo_export|pg_read_file|pg_read_binary_file|pg_write\w*|dblink\w*|set_config|setval|nextval|lo_\w+|pg_reload_conf|pg_rotate_logfile|pg_advisory\w*|pg_sleep\w*|pg_switch_wal|pg_create\w*|pg_drop\w*)\b/i.test(stripped)
    || /\bfor\s+(no\s+key\s+)?(update|share)\b/i.test(stripped)) {
    return { decision: 'deny', rule: 'D-2', msg: 'SQL de escritura/administración bloqueado en postgres MCP' };
  }
  return { decision: 'allow' }; // AG-16: lectura permitida sin confirmación
}

/**
 * Devuelve { decision: 'allow'|'ask'|'deny'|'shell', rule, msg, command? }.
 * 'shell' indica que el llamador debe analizar `command` como PowerShell y luego pedir confirmación.
 */
export function classifyMcp(toolName, input = {}) {
  const n = splitName(toolName);
  if (!n) return { decision: 'ask', rule: 'D-2', msg: `herramienta MCP con nombre no reconocible (${toolName})` };
  const { server, tool } = n;

  if (server === SERVERS.VERCEL) {
    if (VERCEL_DENY.test(tool)) return { decision: 'deny', rule: 'D-2', msg: `Vercel ${tool}: deploy/rollback/variables de entorno/secretos/DNS/borrado bloqueados` };
    if (VERCEL_ASK_READ.test(tool)) return { decision: 'allow' }; // AG-16: lectura de logs permitida
    if (/^(get|list|search|count|aggregate)_/.test(tool) || ['git_namespaces', 'artifact_query', 'search_vercel_documentation'].includes(tool)) return { decision: 'allow' };
    return { decision: 'ask', rule: 'D-2', msg: `Vercel ${tool}: escritura, requiere confirmación` };
  }
  if (server === SERVERS.DRIVE || server === SERVERS.DOCS) {
    const v = byVerb(tool);
    // AG-16: crear y editar documentos está permitido; compartir o borrar pide confirmación.
    if (v === 'deny' || ['share_file', 'delete'].includes(tool)) return { decision: 'ask', rule: 'D-2', msg: `${tool}: comparte o borra documentos, requiere confirmación` };
    return { decision: 'allow' };
  }

  const table = TABLE[server];
  if (table) {
    const pol = table[tool] ?? table['*'] ?? 'verb';
    if (pol === 'sql') return classifySql(input.sql);
    if (pol === 'board') return classifyBoardWrite(tool, input);
    if (pol === 'shell') return { decision: 'shell', rule: 'D-2', msg: 'comando en la terminal del usuario: requiere confirmación', command: input.command };
    const d = pol === 'verb' ? (byVerb(tool) === 'deny' ? 'ask' : byVerb(tool)) : pol;
    if (d === 'allow') return { decision: 'allow' };
    return { decision: d, rule: 'D-2', msg: `${server}/${tool}: ${d === 'deny' ? 'bloqueado' : 'requiere confirmación'}` };
  }

  // Servidor desconocido: conservador por verbo.
  const v = byVerb(tool);
  if (v === 'allow') return { decision: 'allow' };
  return { decision: v, rule: 'D-2', msg: `MCP desconocido ${server}/${tool}: ${v === 'deny' ? 'operación destructiva bloqueada' : 'requiere confirmación'}` };
}
