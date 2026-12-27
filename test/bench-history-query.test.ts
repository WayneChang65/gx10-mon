import assert from 'node:assert/strict';
import test from 'node:test';

import { parseBenchHistoryQuery } from '../src/bench-history.ts';

test('bench history query defaults to the first page of ten rows', () => {
  assert.deepEqual(parseBenchHistoryQuery({}), { page: 1, limit: 10 });
  assert.deepEqual(parseBenchHistoryQuery({ page: '2', limit: '10' }), { page: 2, limit: 10 });
});

test('bench history query rejects invalid page and limit values', () => {
  for (const query of [
    { page: '0' }, { page: '-1' }, { page: '1.5' }, { page: 'abc' }, { page: '' },
    { limit: '0' }, { limit: '101' }, { limit: '1.5' }, { limit: 'abc' }, { limit: '' },
  ]) {
    assert.throws(() => parseBenchHistoryQuery(query), /page|limit/);
  }
});
