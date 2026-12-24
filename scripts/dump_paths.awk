# Where the originals of a dump lie: writes the path of each source into the file "paths". Ends with
# an error when the dump breaks off, which psql would not notice.
#   zstd -dc kb-DATE.sql.zst | awk -v paths=FILE -f scripts/dump_paths.awk
/^COPY public\.sources \(/ {
  cols = $0; sub(/^[^(]*\(/, "", cols); sub(/\).*$/, "", cols)
  n = split(cols, a, /, */)
  for (i = 1; i <= n; i++) if (a[i] == "raw_path") pathidx = i
  insources = 1
  next
}
insources && /^\\\.$/ { insources = 0; next }
insources && pathidx { split($0, f, "\t"); if (f[pathidx] != "\\N") print f[pathidx] > paths }
/^-- PostgreSQL database dump complete/ { complete = NR }
END { if (!complete || NR - complete > 8) exit 3 }
