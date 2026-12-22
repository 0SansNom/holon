const INT_LIKE = new Set(["integer", "short", "byte", "long"]);
const FLOAT_LIKE = new Set(["double", "decimal", "float"]);

export function coerce(raw: string, baseType: string | undefined): unknown {
  if (baseType && (INT_LIKE.has(baseType) || FLOAT_LIKE.has(baseType))) {
    const n = Number(raw);
    if (Number.isNaN(n)) return raw;
    return INT_LIKE.has(baseType) ? Math.trunc(n) : n;
  }
  return raw;
}

export function isNumericBaseType(baseType: string | undefined): boolean {
  return !!baseType && (INT_LIKE.has(baseType) || FLOAT_LIKE.has(baseType));
}

// Blank means "no value"; a fractional integer stays raw so the server
// rejects it instead of it being truncated here.
export function parseParameterInput(raw: string, baseType: string | undefined): unknown {
  if (!isNumericBaseType(baseType)) return raw;
  if (raw.trim() === "") return undefined;
  const n = Number(raw);
  if (Number.isNaN(n) || (INT_LIKE.has(baseType!) && !Number.isInteger(n))) return raw;
  return n;
}
