"""Streaming Excel output; financial decimals are exact text, never Excel floats."""
import csv
import hashlib
from contextlib import suppress
from decimal import Decimal, localcontext, ROUND_HALF_EVEN
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from uuid import uuid4
from xml.parsers import expat
from zipfile import ZipFile

from core.engine import exact_filter_clause
from core.schema import quote
from core.variance import enhanced_query

from openpyxl import Workbook, load_workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.cell.cell import ERROR_CODES
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

REPORTS = {
    'Executive Summary': ['counts', 'revenue', 'hpmn_set', 'vpmn_set', 'matching_summary', 'revenue_attribution'],
    'HPMN Comparison': ['hpmn', 'hpmn_set'],
    'VPMN Comparison': ['vpmn', 'vpmn_set'],
    'HPMN VPMN Comparison': ['pairs'],
    'Data Ingestion Validation': ['validation_files', 'issues'],
    'Operator Comparison': ['hpmn', 'vpmn', 'pairs'],
    'CDR Matching Summary': ['matching_summary'],
    'Rating Mismatch': ['rating_differences'],
    'Legacy Only': ['legacy_only'],
    'SaaS Only': ['saas_only'],
    'Duplicate Ambiguous': ['duplicate_keys', 'ambiguous_records'],
    'Field-Level Differences': ['field_differences'],
    'Revenue Variance Attribution': ['revenue_attribution'],
}
EXCEL_MAX_ROWS = 1_048_576
EXCEL_BATCH_ROWS = 2_000
# Streamlit buffers download data in memory; use the existing local-export cap.
FILTERED_DOWNLOAD_LIMIT_BYTES = 25 * 1024 * 1024
EXTRACT_LIMIT = 50_000
DETAIL_TABLES = {'cdr_details', 'rating_differences', 'legacy_only', 'saas_only', 'duplicate_keys',
                 'ambiguous_records', 'field_differences', 'revenue_attribution', 'issues'}

def cdr_all_records_query(run):
    return _cdr_records_with_source_fields(enhanced_query(run, 'cdr_details'))


def _cdr_records_with_source_fields(details, staged_legacy=None):
    projection = f'd.* EXCLUDE ({staged_legacy})' if staged_legacy else 'd.*'
    legacy = f'd.{staged_legacy}' if staged_legacy else 'l'
    legacy_join = '' if staged_legacy else 'LEFT JOIN legacy l ON d.legacy_id=l.record_id'
    return f'''SELECT {projection},
    coalesce({legacy}.IMSI,s.IMSI) AS IMSI, coalesce({legacy}.ANUM,s.ANUM) AS ANUM,
    coalesce({legacy}.BNUM,s.BNUM) AS BNUM,
    coalesce({legacy}.GPRS_CHARGING_ID,s.GPRS_CHARGING_ID) AS GPRS_CHARGING_ID,
    {legacy}.TAX_AMOUNT_TAP AS legacy_tax_amount, s.TAX_AMOUNT_TAP AS saas_tax_amount,
    {legacy}.FINAL_TAX_AMOUNT AS legacy_final_tax_amount, s.FINAL_TAX_AMOUNT AS saas_final_tax_amount,
    {legacy}.RATE AS legacy_rate, s.RATE AS saas_rate,
    d.rating_difference AS revenue_variance
    FROM ({details}) d {legacy_join}
    LEFT JOIN saas s ON d.saas_id=s.record_id'''


def _checkpoint(callback, event, **details):
    if callback is not None:
        callback({'event': event, **details})


def _cells(sheet, values, header=False):
    for value in values:
        if isinstance(value, Decimal):
            value = format(value, 'f')
        # Excel counts can also exceed 15 significant digits; preserve such integers.
        if isinstance(value, int) and not isinstance(value, bool) and abs(value) >= 10**15:
            value = str(value)
        if header:
            cell = WriteOnlyCell(sheet, value=value)
            cell.data_type = 's'
            cell.font = Font(bold=True, color='FFFFFF')
            cell.fill = PatternFill('solid', fgColor='183153')
            yield cell
        elif isinstance(value, str) and (value.startswith('=') or value in ERROR_CODES):
            cell = WriteOnlyCell(sheet, value=value)
            cell.data_type = 's'  # Keep source text literal, including formulas and Excel errors.
            yield cell
        else:
            yield value


def _sheet(workbook, name, headers, *, detail=False):
    sheet = workbook.create_sheet(name[:31])
    sheet.freeze_panes = 'A2'
    if detail:
        _format_detail_sheet(sheet, headers)
    sheet.append(list(_cells(sheet, headers, True)))
    return sheet


def _format_detail_sheet(sheet, headers):
    """Apply review-friendly formatting without retaining record data in memory."""
    sheet.auto_filter.ref = f'A1:{get_column_letter(len(headers))}1'
    for index, header in enumerate(headers, 1):
        width = 52 if header in ('match_key', 'legacy_file', 'saas_file') else 24
        if header in ('status', 'profile'):
            width = 28
        elif header.endswith('_row') or header.endswith('_count'):
            width = 16
        sheet.column_dimensions[get_column_letter(index)].width = width


def _sha256_file(path, block_size=4 * 1024 * 1024):
    digest = hashlib.sha256()
    with Path(path).open('rb') as handle:
        while block := handle.read(block_size):
            digest.update(block)
    return digest.hexdigest()


def _filtered_query(run, query, filters=None):
    columns = [row[0] for row in run.con.execute(f'DESCRIBE ({query})').fetchall()]
    conditions, parameters = [], []
    for field, value in (filters or {}).items():
        if field not in columns:
            raise ValueError('Unknown filter column.')
        if value in ('', None):
            continue
        conditions.append(f'"{field}" = ?')
        parameters.append(value)
    where = ' WHERE ' + ' AND '.join(conditions) if conditions else ''
    return f'SELECT * FROM ({query}) export_data{where}', parameters


def export_all_records_xlsx(run, destination=None, checkpoint=None, filters=None):
    """Stream every CDR detail row to XLSX, independently of UI pagination."""
    if run.meta['status'] != 'COMPLETED':
        raise ValueError('Record export requires a completed run.')
    destination = Path(destination or run.directory / 'reports')
    destination.mkdir(parents=True, exist_ok=True)
    target = destination / 'CDR_Matching_Details_All_Records.xlsx'
    query, parameters = _filtered_query(run, cdr_all_records_query(run), filters)
    return _export_cdr_xlsx(run, target, query, parameters, checkpoint)


def export_filtered_records_xlsx(run, filters=None, *, expected_rows=None, checkpoint=None,
                                 batch_size=EXCEL_BATCH_ROWS):
    """Export the table's exact selection without pagination or saved-run writes."""
    if run.meta['status'] != 'COMPLETED':
        raise ValueError('Record export requires a completed run.')
    if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size < 1:
        raise ValueError('Excel export batch size must be a positive number of rows.')
    columns = [row[0] for row in run.con.execute('DESCRIBE cdr_details').fetchall()]
    where, parameters = exact_filter_clause(columns, filters)
    details = enhanced_query(run, 'cdr_details')
    export_id = uuid4().hex
    stage = f'filtered_export_{export_id}'
    selected = f'{stage}.main.selected'
    # Execute the detail query and each enrichment join in separate phases so
    # their hash tables do not compete for memory. The scratch database retains
    # SQL types that can change in CSV or Parquet round trips.
    with TemporaryDirectory(dir=run.temp_directory, prefix='filtered-export-') as scratch:
        database = Path(scratch) / 'selected.duckdb'
        run.con.execute(f'ATTACH {quote(str(database))} AS {stage}')
        try:
            count = run.con.execute(
                f'CREATE TABLE {selected} AS SELECT * FROM ({details}) d{where}', parameters
            ).fetchone()[0]
            if expected_rows is not None and count != expected_rows:
                raise ValueError(f'Filtered count changed: table displayed {expected_rows:,}, found {count:,}.'
                                 ' Refresh the table and retry.')
            enriched = f'{stage}.main.enriched'
            legacy = f'legacy_fields_{export_id}'
            run.con.execute(f'''CREATE TABLE {enriched} AS
                SELECT d.*, struct_pack(IMSI := l.IMSI, ANUM := l.ANUM, BNUM := l.BNUM,
                    GPRS_CHARGING_ID := l.GPRS_CHARGING_ID, TAX_AMOUNT_TAP := l.TAX_AMOUNT_TAP,
                    FINAL_TAX_AMOUNT := l.FINAL_TAX_AMOUNT, RATE := l.RATE) AS {legacy}
                FROM {selected} d LEFT JOIN legacy l ON d.legacy_id=l.record_id''')
            run.con.execute(f'DROP TABLE {selected}')
            projection = _cdr_records_with_source_fields(f'SELECT * FROM {enriched}', staged_legacy=legacy)
            query = f'SELECT * FROM ({projection}) export_data'
            folder = run.directory / 'reports'
            folder.mkdir(parents=True, exist_ok=True)
            target = folder / f'CDR_Matching_Details_Filtered_{export_id[:12]}.xlsx'
            return _export_cdr_xlsx(run, target, query, [], checkpoint, expected_rows=count,
                                   percentage_scale=run.settings.decimal_scale, batch_size=batch_size)
        finally:
            run.con.execute(f'DETACH {stage}')


def _rating_variance_percentage(legacy_amount, difference, scale):
    if legacy_amount is None or legacy_amount == 0 or difference is None:
        return None
    with localcontext() as context:
        # Accommodate both DECIMAL(38,scale) operands and a very small denominator.
        context.prec = 80 + scale
        return (difference * 100 / legacy_amount).quantize(Decimal(1).scaleb(-scale), rounding=ROUND_HALF_EVEN)


def _xlsx_sheet_row_counts(path, sheets):
    """Verify saved XML counts without constructing millions of Excel cells."""
    with ZipFile(path) as archive:
        for sheet in sheets:
            rows = 0

            def count_row(name, _attributes):
                nonlocal rows
                if name == 'http://schemas.openxmlformats.org/spreadsheetml/2006/main row':
                    rows += 1

            parser = expat.ParserCreate(namespace_separator=' ')
            parser.StartElementHandler = count_row
            with archive.open(sheet.path.lstrip('/')) as xml:
                parser.ParseFile(xml)
            yield rows


def _discard_sheet_xml(workbook):
    # OpenPyXL 3.1.5 removes write-only sheet files only when archiving each
    # sheet. Workbook.close() by itself leaves these files until process exit.
    for sheet in workbook:
        writer = sheet._writer
        if writer is not None and Path(writer.out).exists():
            try:
                if not sheet.closed:
                    with suppress(Exception):
                        sheet.close()
            finally:
                writer.close()
                writer.cleanup()


def _export_cdr_xlsx(run, target, query, parameters, checkpoint=None, expected_rows=None,
                     percentage_scale=None, batch_size=EXCEL_BATCH_ROWS):
    """Shared bounded-memory writer for existing and filtered CDR exports."""
    temporary = target.with_suffix('.tmp.xlsx')
    workbook = Workbook(write_only=True)
    written = 0
    try:
        _checkpoint(checkpoint, 'all_records_export_start', target=str(target))
        # DuckDB's SELECT produces a native streaming result. Python receives
        # bounded tuples (including Decimal values) through fetchmany().
        cursor = run.con.execute(query, parameters)
        headers = [column[0] for column in cursor.description]
        add_percentage = percentage_scale is not None and 'Rating Variance (%)' not in headers
        if add_percentage:
            amount_index, difference_index = headers.index('legacy_amount'), headers.index('rating_difference')
            headers.append('Rating Variance (%)')
        sheet = _sheet(workbook, 'CDR Matching Details', headers, detail=True)
        rows_per_sheet = EXCEL_MAX_ROWS - 1
        while rows := cursor.fetchmany(batch_size):
            for row in rows:
                if add_percentage:
                    row = (*row, _rating_variance_percentage(row[amount_index], row[difference_index], percentage_scale))
                if written and written % rows_per_sheet == 0:
                    sheet.close()
                    sheet = _sheet(workbook, f'CDR Details {written // rows_per_sheet + 1}', headers, detail=True)
                sheet.append(_cells(sheet, row))
                written += 1
            _checkpoint(checkpoint, 'all_records_batch', rows_written=written)
        if expected_rows is not None and written != expected_rows:
            raise ValueError(f'Filtered export count mismatch: expected {expected_rows}, found {written}.')
        with temporary.open('w+b') as archive:
            workbook.save(archive)
        expected_counts = [1 + min(rows_per_sheet, written - offset)
                           for offset in range(0, max(written, 1), rows_per_sheet)]
        verified_counts = list(_xlsx_sheet_row_counts(temporary, workbook.worksheets))
        if verified_counts != expected_counts:
            raise ValueError(f'XLSX worksheet row count mismatch: expected {expected_counts}, found {verified_counts}.')
        digest = _sha256_file(temporary)
        temporary.replace(target)
    except BaseException:
        try:
            _discard_sheet_xml(workbook)
        finally:
            temporary.unlink(missing_ok=True)
        raise
    finally:
        workbook.close()
    _checkpoint(checkpoint, 'all_records_export_complete', target=str(target), rows=written,
                bytes=target.stat().st_size, sha256=digest)
    return target, written, digest


def export_all_records_csv(run, destination=None, checkpoint=None, filters=None):
    """Stream every selected CDR detail row as UTF-8 semicolon-delimited CSV."""
    if run.meta['status'] != 'COMPLETED':
        raise ValueError('Record export requires a completed run.')
    destination = Path(destination or run.directory / 'reports')
    destination.mkdir(parents=True, exist_ok=True)
    target = destination / 'CDR_Matching_Details_All_Records.csv'
    temporary = target.with_suffix('.tmp.csv')
    query, parameters = _filtered_query(run, cdr_all_records_query(run), filters)
    expected = run.con.execute(f'SELECT count(*) FROM ({query}) selected', parameters).fetchone()[0]
    _checkpoint(checkpoint, 'all_records_export_start', target=str(target), format='csv')
    try:
        run.con.execute(
            f"COPY ({query}) TO {quote(str(temporary))} "
            "(FORMAT CSV, HEADER TRUE, DELIMITER ';')", parameters)
        with temporary.open('r', encoding='utf-8', newline='') as handle:
            reader = csv.reader(handle, delimiter=';')
            next(reader, None)
            actual = sum(1 for _ in reader)
        if actual != expected:
            raise ValueError(f'CSV row count mismatch: expected {expected}, found {actual}.')
        temporary.replace(target)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    digest = _sha256_file(target)
    _checkpoint(checkpoint, 'all_records_export_complete', target=str(target), format='csv', rows=actual,
                bytes=target.stat().st_size, sha256=digest)
    return target, actual, digest


def export_all_records(run, format='csv', destination=None, checkpoint=None, filters=None):
    if format == 'csv':
        return export_all_records_csv(run, destination, checkpoint, filters)
    if format == 'xlsx':
        return export_all_records_xlsx(run, destination, checkpoint, filters)
    raise ValueError('All-records format must be csv or xlsx.')


def _query_sheet(workbook, run, table, limit=EXTRACT_LIMIT, checkpoint=None):
    order = ' ORDER BY source,match_key,record_id' if table == 'ambiguous_records' else ''
    _checkpoint(checkpoint, 'table_extract_start', table=table, limit=limit)
    query = enhanced_query(run, table)
    cursor = run.con.execute(f'SELECT * FROM ({query}) report_data{order} LIMIT {int(limit)}')
    headers = [c[0] for c in cursor.description]
    part, written = 1, 1
    sheet = _sheet(workbook, table, headers)
    while rows := cursor.fetchmany(2000):
        for row in rows:
            if written == EXCEL_MAX_ROWS:
                part += 1
                sheet = _sheet(workbook, f'{table}_{part}', headers)
                written = 1
            sheet.append(list(_cells(sheet, row)))
            written += 1
        _checkpoint(checkpoint, 'table_batch', table=table, rows_written=written - 1)
    _checkpoint(checkpoint, 'table_extract_complete', table=table, rows_written=written - 1)


def export_report(run, report, destination=None, checkpoint=None):
    started = perf_counter()
    if report not in REPORTS:
        raise ValueError('Unknown report.')
    if report != 'Data Ingestion Validation' and run.meta['status'] != 'COMPLETED':
        raise ValueError('Reconciliation reports require a successfully validated, completed run.')
    destination = Path(destination or run.directory / 'reports')
    destination.mkdir(parents=True, exist_ok=True)
    target = destination / (report.replace(' ', '_') + '.xlsx')
    _checkpoint(checkpoint, 'report_start', report=report, target=str(target))
    workbook = Workbook(write_only=True)
    sheet = _sheet(workbook, 'Run Metadata', ['property', 'value'])
    values = {key: run.meta.get(key) for key in ('run_id', 'status', 'result', 'traffic_date', 'created_at', 'completed_at', 'processing_seconds', 'issue_count', 'error')}
    values.update(date_ranges=str(run.meta.get('date_ranges', {})), normalization_options=str(run.meta.get('options', {})),
                  financial_policy='Exact DECIMAL(38,scale); amounts and variances exported as TEXT to retain all digits.',
                  variance_definition='Signed variance = SaaS - Legacy; absolute variance = abs(SaaS - Legacy).',
                  scope='Aggregate and composite-key reconciliation. Duplicate keys are unresolved; no arbitrary pairing.',
                  extract_policy=f'Each Excel result table is bounded to {EXTRACT_LIMIT} rows. Use CSV/Parquet for complete detail.',
                  matching_profiles=str(run.meta.get('matching_profiles', {})),
                  stage_seconds=str(run.meta.get('stage_seconds', {})))
    for key, value in values.items():
        sheet.append(list(_cells(sheet, [key, 'See actual source date ranges' if value is None and key == 'traffic_date' else 'Not applicable' if value is None else str(value)])))
    columns = ['source', 'filename', 'path', 'sheet', 'bytes', 'modified_ns', 'sha256_before', 'sha256_after',
               'sha256_verified', 'sha256_seconds', 'rows', 'status', 'issue_count', 'invalid_rows', 'error']
    sheet = _sheet(workbook, 'Source Files', columns)
    for record in run.meta['files']:
        sheet.append(list(_cells(sheet, [record.get(key) for key in columns])))
    coverage = _sheet(workbook, 'Extract Coverage', ['table', 'available_rows', 'exported_rows', 'truncated'])
    for table in REPORTS[report]:
        if run.con.execute('SELECT count(*) FROM information_schema.tables WHERE table_name=?', [table]).fetchone()[0]:
            _checkpoint(checkpoint, 'table_count_start', report=report, table=table)
            has_members = run.con.execute(
                "SELECT count(*) FROM information_schema.tables WHERE table_name='ambiguous_members'"
            ).fetchone()[0]
            count_table = 'ambiguous_members' if table == 'ambiguous_records' and has_members else table
            total = run.con.execute(f'SELECT count(*) FROM {count_table}').fetchone()[0]
            _checkpoint(checkpoint, 'table_count_complete', report=report, table=table, rows=total)
            coverage.append(list(_cells(coverage, [table, total, min(total, EXTRACT_LIMIT), total > EXTRACT_LIMIT])))
            _query_sheet(workbook, run, table, checkpoint=checkpoint)
    temporary = target.with_suffix('.tmp.xlsx')
    _checkpoint(checkpoint, 'workbook_save_start', report=report, temporary=str(temporary))
    try:
        workbook.save(temporary)
        verification = load_workbook(temporary, read_only=True, data_only=False)
        try:
            required = {'Run Metadata', 'Source Files', 'Extract Coverage'}
            if not required.issubset(verification.sheetnames):
                raise ValueError('Generated workbook is missing required evidence sheets.')
        finally:
            verification.close()
        _checkpoint(checkpoint, 'workbook_save_complete', report=report, bytes=temporary.stat().st_size)
        temporary.replace(target)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    run.meta['reporting_seconds'] = run.meta.get('reporting_seconds', 0) + perf_counter() - started
    run.save()
    _checkpoint(checkpoint, 'report_complete', report=report, target=str(target), bytes=target.stat().st_size)
    return target


def export_detail(run, table, format='csv', destination=None, filters=None, checkpoint=None):
    """DuckDB streams complete local detail without Python dataframe materialization."""
    if table not in DETAIL_TABLES or format not in ('csv', 'parquet'):
        raise ValueError('Unknown detail table or export format.')
    if run.meta['status'] != 'COMPLETED' and table != 'issues':
        raise ValueError('Detail exports require a completed run.')
    query = enhanced_query(run, table)
    columns = [row[0] for row in run.con.execute(f'DESCRIBE ({query})').fetchall()]
    conditions, parameters = [], []
    for field, value in (filters or {}).items():
        if field not in columns:
            raise ValueError('Unknown filter column.')
        if value is None:
            conditions.append(f'"{field}" IS NULL')
        else:
            conditions.append(f'"{field}" = ?')
            parameters.append(value)
    where = ' WHERE ' + ' AND '.join(conditions) if conditions else ''
    folder = Path(destination or run.directory / 'reports')
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f'{table}.{format}'
    temporary = target.with_suffix('.tmp.' + format)
    started = perf_counter()
    _checkpoint(checkpoint, 'parquet_export_start' if format == 'parquet' else 'csv_export_start',
                table=table, target=str(target))
    options = 'FORMAT CSV, HEADER TRUE' if format == 'csv' else 'FORMAT PARQUET, COMPRESSION ZSTD'
    previous_threads = run.con.execute("SELECT current_setting('threads')").fetchone()[0]
    run.con.execute('SET threads=1')
    try:
        run.con.execute(f'COPY (SELECT * FROM ({query}) report_data{where}) TO {quote(str(temporary))} ({options})', parameters)
        if format == 'parquet':
            exported_columns = [row[0] for row in run.con.execute(
                'DESCRIBE SELECT * FROM read_parquet(?)', [str(temporary)]).fetchall()]
            if exported_columns != columns:
                raise ValueError(f'{table} Parquet export schema does not match the source table.')
            exported_rows = run.con.execute(
                'SELECT count(*) FROM read_parquet(?)', [str(temporary)]).fetchone()[0]
            expected_rows = run.con.execute(
                f'SELECT count(*) FROM ({query}) report_data{where}', parameters).fetchone()[0]
            if exported_rows != expected_rows:
                raise ValueError(f'{table} Parquet export row count mismatch: expected {expected_rows}, found {exported_rows}.')
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    finally:
        run.con.execute(f'SET threads={int(previous_threads)}')
    temporary.replace(target)
    run.meta['reporting_seconds'] = run.meta.get('reporting_seconds', 0) + perf_counter() - started
    run.save()
    _checkpoint(checkpoint, 'parquet_export_complete' if format == 'parquet' else 'csv_export_complete',
                table=table, target=str(target), bytes=target.stat().st_size)
    return target
