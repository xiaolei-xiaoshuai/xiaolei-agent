# univer-mcp

MCP server that operates Univer (open-source spreadsheet engine, dream-num/univer)
headlessly in Node. Exposes create/read/write/rows/cells/sheets/save/load/formula
tools to any MCP client.

## Run

```
node dist/index.js
```
(or `node_modules/.bin/univer-mcp` after `pnpm install && pnpm build`)

Stdio transport. One in-memory Univer runtime per process; workbooks persist only
until the server exits unless you `univer_save` to a JSON file.

## Tools
- univer_create_workbook {id?, name?, sheet_names?}
- univer_read_cells      {workbook_id?, sheet?, range?}
- univer_write_cells     {workbook_id?, sheet?, range, values}
- univer_set_cell        {workbook_id?, sheet?, cell, value, bold?, fontSize?, fill_color?, align?}
- univer_add_sheet       {workbook_id?, name}
- univer_list_sheets     {workbook_id?}
- univer_get_sheet_meta  {workbook_id?, sheet?}
- univer_save            {workbook_id?, file_path}
- univer_load            {file_path, workbook_id?}
- univer_eval_formula    {workbook_id?, sheet?, cell, formula}

Notes:
- Data-plane only (render engine + sheets + formula). UI/network plugins are dropped,
  so it runs in plain Node with no DOM.
- `univer_eval_formula` stores the formula but its computed value needs a formula
  worker; returns null without `workerURL`.
- Locale: minimal enUS pack is loaded at startup so sheet permission checks pass.
