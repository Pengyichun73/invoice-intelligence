export function filterFieldRows(rows, query, missingOnly = false) {
  const text = String(query || '').trim().toLocaleLowerCase()
  return rows.filter(row => (!missingOnly || row.value === null || row.value === undefined || row.value === '')
    && (!text || `${row.name} ${row.path}`.toLocaleLowerCase().includes(text)))
}
