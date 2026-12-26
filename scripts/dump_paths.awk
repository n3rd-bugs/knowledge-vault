# Write the paths of originals and the versions of applied migrations. Ends with
# an error when the dump breaks off, which psql would not notice.
#   zstd -dc kb-DATE.sql.zst | awk -v paths=FILE -f scripts/dump_paths.awk
/^COPY public\.(sources|schema_migrations) \(/ {
  sources = ($2 == "public.sources")
  field = sources ? "raw_path" : "version"
  dest = sources ? paths : versions
  cols = $0; sub(/^[^(]*\(/, "", cols); sub(/\).*$/, "", cols)
  n = split(cols, a, /, */)
  for (i = 1; i <= n; i++) if (a[i] == field) col = i
  next
}
col && /^\\\.$/ { col = 0; next }
col && dest { split($0, f, "\t"); if (f[col] != "\\N") print f[col] > dest }
/^-- PostgreSQL database dump complete/ { complete = NR }
END { if (!complete || NR - complete > 8) exit 3 }
