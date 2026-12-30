import test from 'node:test'
import assert from 'node:assert/strict'
import { PGlite } from '@electric-sql/pglite'
import { inputHash, pages } from '../db_loader/load.mjs'

test('loader rejects empty or imprecise input', () => {
  assert.throws(() => inputHash('  '), /empty JSONL/)
  assert.throws(() => inputHash('{"id":9007199254740993}'), /numeric precision/)
  assert.equal(inputHash('{"id":1}\n{"id":2}'), inputHash('{"id":1}\r\n{"id":2}\n'))
  assert.notEqual(inputHash('{"id":1}'), inputHash('{"id":2}'))
})
test('memory-only loader pagination without historical DDL', async () => {
  const db = new PGlite()
  try {
    await db.exec("CREATE SCHEMA venfit; CREATE TABLE venfit.product(product_id integer primary key); INSERT INTO venfit.product VALUES (2),(1)")
    const ids = []
    for await (const chunk of pages(db, 'product', 'x.product_id')) ids.push(...chunk.map(x=>x.pk))
    assert.deepEqual(ids, [1,2])
    await assert.rejects(pages(db,'unknown','*').next(), /unknown table/)
  } finally {
    await db.close()
  }
})
