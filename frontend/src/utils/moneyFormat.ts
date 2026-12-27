// Display only. Keep the original decimal value for editing and calculations.
const moneyFormatter = new Intl.NumberFormat('en-IN', {
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});

export function formatMoney(value: unknown, empty = '—'): string {
  if (value === null || value === undefined || String(value).trim() === '') return empty;
  const number = Number(value);
  return Number.isFinite(number) ? moneyFormatter.format(number) : empty;
}
