// Tablero de la Torre después del corte (fase 3b): las colecciones viejas quedan en sólo lectura.
// CORTE_HECHO es true desde el corte; acá se prueban los dos modos directamente.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { classifyBoardWrite, CORTE_HECHO, TORRE_BOARD_SLUG } from '../lib/mcp.mjs';

const w = (ops) => ({ slug: TORRE_BOARD_SLUG, ops });

test('el corte está hecho: CORTE_HECHO es true', () => {
  assert.equal(CORTE_HECHO, true);
});

test('después del corte, toda escritura a integracion, lotes, roadmaps, bandeja y permisos pide confirmación', () => {
  for (const c of ['integracion', 'lotes', 'roadmaps', 'bandeja', 'permisos']) {
    assert.equal(classifyBoardWrite('db_write', w([{ op: 'merge', path: `${c}/x`, data: { nota: 'n' } }]), { corte: true }).decision, 'ask', c);
    assert.equal(classifyBoardWrite('db_str_replace', { slug: TORRE_BOARD_SLUG, path: `${c}/x`, field: 'nota' }, { corte: true }).decision, 'ask', c);
    assert.equal(classifyBoardWrite('db_write', w([{ op: 'merge', path: `${c}/x`, data: { nota: 'n' } }]), { corte: false }).decision, 'allow', `${c} antes del corte`);
  }
});

test('después del corte, tareas, recursos, bitacora y sesiones siguen igual', () => {
  const corte = { corte: true };
  assert.equal(classifyBoardWrite('db_write', w([{ op: 'merge', path: 'tareas/t1', ifVersion: 2, data: { estado: 'en-curso' } }]), corte).decision, 'allow');
  assert.equal(classifyBoardWrite('db_write', w([{ op: 'update', path: 'recursos/r1', ifVersion: 2, data: { tarea: 't1' } }]), corte).decision, 'allow');
  assert.equal(classifyBoardWrite('db_write', w([{ op: 'set', path: 'bitacora/b1', data: { at: 'x', que: 'merge' } }]), corte).decision, 'allow');
  assert.equal(classifyBoardWrite('db_write', w([{ op: 'merge', path: 'sesiones/s1', data: { estado: 'trabajando' } }]), corte).decision, 'allow');
});
