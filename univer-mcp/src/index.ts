#!/usr/bin/env node
import { McpServer } from '@modelcontextprotocol/sdk/server/mcp.js';
import { StdioServerTransport } from '@modelcontextprotocol/sdk/server/stdio.js';
import { z } from 'zod';
import { Univer, LocaleType } from '@univerjs/core';
import { FUniver } from '@univerjs/core/facade';
import { UniverSheetsCorePreset } from '@univerjs/preset-sheets-core';
import * as path from 'node:path';
import * as fs from 'node:fs';

interface UniverState {
    univer: Univer;
    api: any;
}

let state: UniverState | null = null;

function getUniver(): UniverState {
    if (state) return state;
    const univer = new Univer({ headless: true } as any);
    const preset = UniverSheetsCorePreset({ workerURL: undefined } as any);
    // Headless: keep only the data-plane plugins; drop UI / network / render plugins
    // that require a DOM (window) and would crash in plain Node.
    const DATA_ONLY = new Set([
        'UNIVER_RENDER_ENGINE_PLUGIN',
        'DOCS_PLUGIN',
        'UNIVER_ENGINE_FORMULA_PLUGIN',
        'SHEET_PLUGIN',
        'SHEET_NUMFMT_PLUGIN',
        'SHEETS_FORMULA_PLUGIN',
    ]);
    const plugins: any[] = [];
    for (const entry of preset.plugins) {
        const ctor: any = Array.isArray(entry) ? entry[0] : entry;
        const cfg: any = Array.isArray(entry) ? entry[1] : undefined;
        const name: string | undefined = ctor?.pluginName;
        if (name && DATA_ONLY.has(name)) {
            plugins.push(cfg !== undefined ? [ctor, cfg] : [ctor]);
        }
    }
    if (plugins.length === 0) {
        throw new Error('No data-plane plugins found in UniverSheetsCorePreset; is the preset shape correct?');
    }
    univer.registerPlugins(plugins as any);
    const api = FUniver.newAPI(univer);
    // LocaleService must be initialized or sheet permission checks throw.
    // A minimal enUS pack is enough to satisfy lookups used by data-plane commands.
    try {
        api.loadLocales?.(LocaleType.EN_US, { 'permission_check': 'check' } as any);
        api.setLocale?.(LocaleType.EN_US);
    } catch { /* non-fatal */ }
    state = { univer, api };
    return state;
}

function jsonResult(obj: unknown): any {
    return { content: [{ type: 'text' as const, text: JSON.stringify(obj, null, 2) }] };
}

function getSheetTarget(workbookId?: string, sheetName?: string) {
    const { api } = getUniver();
    let wb: any;
    if (workbookId) {
        wb = api.getWorkbook(workbookId);
    } else {
        wb = api.getActiveWorkbook();
    }
    if (!wb) {
        throw new Error(workbookId ? `Workbook '${workbookId}' not found` : 'No active workbook. Call univer_create_workbook first or specify workbook_id.');
    }
    let ws: any;
    if (sheetName) {
        ws = wb.getSheetByName?.(sheetName) ?? wb.getSheet?.(sheetName);
        if (!ws) {
            // fallback: resolve by name through the raw snapshot
            const snap = wb.getData?.() ?? {};
            for (const sid of snap.sheetOrder ?? []) {
                if (snap.sheets?.[sid]?.name === sheetName) {
                    ws = wb.getSheet(sid);
                    break;
                }
            }
        }
    } else {
        ws = wb.getActiveSheet?.() ?? (wb.getSheet?.(wb.getData?.()?.sheetOrder?.[0]));
    }
    if (!ws) {
        throw new Error(sheetName ? `Sheet '${sheetName}' not found in workbook` : 'No active sheet found.');
    }
    return { wb, ws, workbookId: wb.getId(), sheetName: ws.getSheetName?.() ?? ws.getName?.() };
}

const server = new McpServer({
    name: 'univer',
    version: '0.1.0',
});

server.tool(
    'univer_create_workbook',
    'Create a new Univer spreadsheet. Returns the workbook id. Optional initial sheet names and data.',
    {
        id: z.string().optional().describe('Workbook id. Auto-generated if omitted.'),
        name: z.string().optional().describe('Display name of the workbook.'),
        sheet_names: z.array(z.string()).optional().describe('Initial sheet names, e.g. ["Sheet1","Sheet2"].'),
    },
    async (args: any) => {
        const { api } = getUniver();
        const id = args.id ?? `wb_${Date.now().toString(36)}`;
        const sheet_names = args.sheet_names ?? ['Sheet1'];
        const sheets: any = {};
        const sheetOrder: string[] = [];
        sheet_names.forEach((n: string, i: number) => {
            const sheetId = `sheet_${i}`;
            sheets[sheetId] = {
                id: sheetId,
                name: n,
                tabColor: '',
                hidden: 0,
                freeze: { x: 0, y: 0 },
                rowCount: 20,
                columnCount: 10,
                zoomRatio: 100,
                scrollTop: 0,
                scrollLeft: 0,
                defaultColumnWidth: 80,
                defaultRowHeight: 20,
                mergeData: [],
                cellData: {},
            };
            sheetOrder.push(sheetId);
        });
        const wb = api.createWorkbook({
            id,
            name: args.name ?? 'Untitled',
            appVersion: '1.5.2',
            locale: 'enUS',
            styles: {},
            sheetOrder,
            sheets,
        } as any);
        return jsonResult({ ok: true, workbook_id: id, name: args.name ?? 'Untitled', sheets: sheet_names });
    },
);

server.tool(
    'univer_read_cells',
    'Read cell values from a sheet. Range like "A1:C10" or the used range by default.',
    {
        workbook_id: z.string().optional(),
        sheet: z.string().optional().describe('Sheet name. Defaults to active sheet.'),
        range: z.string().optional().describe('Cell range e.g. "A1:F20". Defaults to used range.'),
    },
    async (args: any) => {
        const { wb, ws, workbookId, sheetName } = getSheetTarget(args.workbook_id, args.sheet);
        let range: any;
        if (args.range) {
            range = ws.getRange(args.range);
        } else {
            range = ws.getUsedRange?.();
        }
        if (!range) {
            return jsonResult({ workbook_id: workbookId, sheet: sheetName, range: args.range ?? 'used', values: [] });
        }
        const values = range.getValues?.() ?? range.getValue?.();
        return jsonResult({ workbook_id: workbookId, sheet: sheetName, range: args.range ?? 'used', values });
    },
);

server.tool(
    'univer_write_cells',
    'Write a 2D array (or a single value) to a cell range.',
    {
        workbook_id: z.string().optional(),
        sheet: z.string().optional(),
        range: z.string().describe('Target range e.g. "A1:B5".'),
        values: z.union([z.array(z.array(z.unknown())), z.unknown()]).describe('2D array of values, or a single value to fill.'),
    },
    async (args: any) => {
        const { ws } = getSheetTarget(args.workbook_id, args.sheet);
        const range = ws.getRange(args.range);
        if (!range) throw new Error(`Invalid range '${args.range}'`);
        if (Array.isArray(args.values)) {
            range.setValues?.(args.values as any);
        } else {
            range.setValue?.(args.values as any);
        }
        return jsonResult({ ok: true, range: args.range });
    },
);

server.tool(
    'univer_set_cell',
    'Set a single cell value. Optionally set bold, font size, fill color, alignment.',
    {
        workbook_id: z.string().optional(),
        sheet: z.string().optional(),
        cell: z.string().describe('Cell reference e.g. "A1".'),
        value: z.unknown().describe('The value to set.'),
        bold: z.boolean().optional(),
        fontSize: z.number().optional(),
        fill_color: z.string().optional().describe('Hex color e.g. "#FF0000".'),
        align: z.enum(['left', 'center', 'right']).optional(),
    },
    async (args: any) => {
        const { ws } = getSheetTarget(args.workbook_id, args.sheet);
        const range = ws.getRange(args.cell);
        if (!range) throw new Error(`Invalid cell '${args.cell}'`);
        range.setValue(args.value as any);
        if (args.bold !== undefined) range.setBold?.(args.bold);
        if (args.fontSize !== undefined) range.setFontSize?.(args.fontSize);
        if (args.fill_color) range.setFillColor?.(args.fill_color);
        if (args.align) range.setHorizontalAlignment?.(args.align);
        return jsonResult({ ok: true, cell: args.cell, value: args.value });
    },
);

server.tool(
    'univer_add_sheet',
    'Add a new sheet to a workbook.',
    {
        workbook_id: z.string().optional(),
        name: z.string().describe('Name for the new sheet.'),
        row_count: z.number().optional().describe('Initial row count. Default 20.'),
        column_count: z.number().optional().describe('Initial column count. Default 10.'),
    },
    async (args: any) => {
        const { wb } = getSheetTarget(args.workbook_id);
        const ws = wb.create?.(args.name);
        if (!ws) throw new Error('wb.create (add sheet) not available in this preset version');
        return jsonResult({ ok: true, workbook_id: wb.getId(), new_sheet: args.name });
    },
);

server.tool(
    'univer_list_sheets',
    'List all sheets in a workbook with ids and names.',
    {
        workbook_id: z.string().optional(),
    },
    async (args: any) => {
        const { wb } = getSheetTarget(args.workbook_id);
        const sheets = wb.getSheets?.() ?? [];
        const out = sheets.map((ws: any) => ({
            id: ws.getSheetId?.() ?? ws.id,
            name: ws.getSheetName?.() ?? ws.name,
        }));
        return jsonResult({ workbook_id: wb.getId(), sheets: out });
    },
);

server.tool(
    'univer_get_sheet_meta',
    'Get sheet metadata: used range, dimensions.',
    {
        workbook_id: z.string().optional(),
        sheet: z.string().optional(),
    },
    async (args: any) => {
        const { wb, ws, workbookId, sheetName } = getSheetTarget(args.workbook_id, args.sheet);
        const snap = wb.getWorkbook?.()?.getSnapshot?.() ?? {};
        const sheetSnap = snap.sheets?.[ws.getSheetId?.()] ?? {};
        const cellData = sheetSnap.cellData ?? {};
        let maxRow = -1;
        let maxCol = -1;
        for (const [rk, cv] of Object.entries(cellData)) {
            const r = Number(rk);
            if (r > maxRow) maxRow = r;
            for (const ck of Object.keys(cv ?? {})) {
                const c = Number(ck);
                if (c > maxCol) maxCol = c;
            }
        }
        const used_range = maxRow < 0 ? null : `A1:${String.fromCharCode(65+maxCol)}${maxRow+1}`;
        return jsonResult({
            workbook_id: workbookId,
            sheet: sheetName,
            used_range,
            max_row: maxRow < 0 ? 0 : maxRow + 1,
            max_column: maxCol < 0 ? 0 : maxCol + 1,
            row_count: sheetSnap.rowCount,
            column_count: sheetSnap.columnCount,
        });
    },
);

server.tool(
    'univer_save',
    'Save the workbook to a JSON file on disk (Univer native format).',
    {
        workbook_id: z.string().optional(),
        file_path: z.string().describe('Destination path e.g. ~/workspace/sheet.json'),
    },
    async (args: any) => {
        const target = getSheetTarget(args.workbook_id);
        const data = target.wb.getWorkbook?.()?.getSnapshot?.() ?? target.wb.getData?.();
        if (!data) throw new Error('Could not extract workbook snapshot');
        const resolved = path.resolve(process.env.HOME ?? '', args.file_path);
        fs.mkdirSync(path.dirname(resolved), { recursive: true });
        fs.writeFileSync(resolved, JSON.stringify(data, null, 2));
        return jsonResult({ ok: true, file_path: resolved, bytes: fs.statSync(resolved).size });
    },
);

server.tool(
    'univer_load',
    'Load a Univer workbook JSON file into memory.',
    {
        file_path: z.string().describe('Path to a Univer workbook JSON file.'),
        workbook_id: z.string().optional().describe('Assign a specific id on load. Defaults to file basename.'),
    },
    async (args: any) => {
        const { api } = getUniver();
        const resolved = path.resolve(process.env.HOME ?? '', args.file_path);
        const data = JSON.parse(fs.readFileSync(resolved, 'utf-8'));
        const id = args.workbook_id ?? path.basename(resolved, '.json');
        api.createWorkbook({ id, name: data.name ?? id, locale: data.locale ?? 'enUS', ...data } as any);
        return jsonResult({ ok: true, workbook_id: id, file_path: resolved });
    },
);

server.tool(
    'univer_eval_formula',
    'Set a formula in a cell and read back the computed value.',
    {
        workbook_id: z.string().optional(),
        sheet: z.string().optional(),
        cell: z.string().describe('Cell where the formula will be placed, e.g. "A1".'),
        formula: z.string().describe('Formula string, e.g. "=SUM(B1:B10)".'),
    },
    async (args: any) => {
        const { ws } = getSheetTarget(args.workbook_id, args.sheet);
        const range = ws.getRange(args.cell);
        if (!range) throw new Error(`Invalid cell '${args.cell}'`);
        range.setValue(args.formula.startsWith('=') ? args.formula : `=${args.formula}`);
        const value = range.getValue?.();
        const computed = range.getFormulaResult?.() ?? value;
        return jsonResult({ cell: args.cell, formula: args.formula, raw_value: value, computed });
    },
);

// --- transport ---
const transport = new StdioServerTransport();
await server.connect(transport);
process.stderr.write('[univer-mcp] ready on stdio\n');
