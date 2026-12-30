/* @hermes {
  "description": "The tables on the current page as arrays of rows (header row first). Runs on the tab you pass.",
  "args": {"max_tables": {"default": 5, "description": "how many tables"}, "max_rows": {"default": 100, "description": "rows per table"}}
} */
return $$("table").filter((t) => t.rows.length).slice(0, args.max_tables).map((t, i) => ({
  index: i, caption: (t.caption && t.caption.innerText.trim()) || null,
  rows: [...t.rows].slice(0, args.max_rows).map((r) => [...r.cells].map((c) => c.innerText.trim().replace(/\s+/g, " "))),
}));
