export interface BenchHistoryQuery {
  page: number;
  limit: number;
}

const positiveInteger = (value: string | undefined, fallback: number, name: string): number => {
  if (value === undefined) return fallback;
  if (!/^[1-9]\d*$/.test(value)) throw new Error(`${name} must be a positive integer`);
  const parsed = Number(value);
  if (!Number.isSafeInteger(parsed)) throw new Error(`${name} is too large`);
  return parsed;
};

export function parseBenchHistoryQuery(query: Record<string, string | undefined>): BenchHistoryQuery {
  const page = positiveInteger(query.page, 1, 'page');
  const limit = positiveInteger(query.limit, 10, 'limit');
  if (limit > 100) throw new Error('limit must not exceed 100');
  return { page, limit };
}
