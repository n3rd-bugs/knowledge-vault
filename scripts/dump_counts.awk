# What a plain SQL dump holds, counted in the dump itself: rows of items, chunks and relations,
# and the chunks without a meaning vector. backup.sh writes it beside every dump, and trial.sh and
# rescue.sh compare it with what a database holds after loading one.
#   zstd -dc kb-DATE.sql.zst | awk -f scripts/dump_counts.awk
/^COPY public\.(items|chunks|relations) \(/ {
  tbl = $2; sub(/^public\./, "", tbl); incopy = 1
  embidx = ididx = 0
  if (tbl == "chunks" || tbl == "items") {
    # column list between the parens, e.g. COPY public.chunks (id, item_id, embedding, ...)
    cols = $0; sub(/^[^(]*\(/, "", cols); sub(/\).*$/, "", cols)
    n = split(cols, a, /, */)
    for (i = 1; i <= n; i++) {
      if (a[i] == "embedding") embidx = i
      if (a[i] == "id") ididx = i
    }
  }
  next
}
incopy && /^\\\.$/ { incopy = 0; next }
incopy {
  rows[tbl]++
  if (tbl == "items" && ididx) {
    split($0, f, "\t")
    id = f[ididx] + 0
    if (id > highest) highest = id
    if (id <= limit) kept++
  }
  if (tbl == "chunks" && embidx > 0) { split($0, f, "\t"); if (f[embidx] == "\\N") nullemb++ }
}
END {
  printf "items=%d\nchunks=%d\nrelations=%d\nchunks_null_embedding=%d\n", \
    rows["items"], rows["chunks"], rows["relations"], nullemb
  printf "items_max=%.0f\n", highest
  if (limit != "") printf "items_kept=%d\n", kept
}
