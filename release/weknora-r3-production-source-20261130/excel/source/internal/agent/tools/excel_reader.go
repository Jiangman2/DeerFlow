package tools

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"time"
)

const excelInputLimit = 64 * 1024 * 1024
const excelOutputLimit = 256 * 1024 * 1024
const excelReaderEntrypoint = "/app/table-reader/run.py"
const excelReaderDeadline = 120 * time.Second

// This bounds parser memory independently of queue worker and model concurrency.
// Cancellation also applies while waiting for the local parser slot.
var excelReaderSlots = make(chan struct{}, 2)
var excelReaderCode = regexp.MustCompile(`^[A-Z][A-Z0-9_]{0,79}$`)
var excelTableName = regexp.MustCompile(`^[A-Za-z_][A-Za-z0-9_]*$`)

type excelSheetReceipt struct {
	Index         int    `json:"sheet_index"`
	Status        string `json:"status"`
	CSV           string `json:"csv"`
	DataRows      int64  `json:"data_rows"`
	PopulatedRows int64  `json:"populated_rows"`
	Columns       int    `json:"columns"`
}

type excelReceipt struct {
	Schema string              `json:"schema"`
	Status string              `json:"status"`
	Format string              `json:"format"`
	Code   string              `json:"error_code"`
	Sheets []excelSheetReceipt `json:"sheets"`
}

// Keep draining child output but retain only the fixed bound. No source cells,
// paths or library traceback are included in returned application errors.
type excelBoundedOutput struct {
	bytes.Buffer
	limit    int
	overflow bool
}

func (b *excelBoundedOutput) Write(p []byte) (int, error) {
	n := len(p)
	remaining := b.limit - b.Len()
	if len(p) > remaining {
		b.overflow = true
		p = p[:remaining]
	}
	_, _ = b.Buffer.Write(p)
	return n, nil
}

func runExcelReader(ctx context.Context, source, output, entrypoint string, deadline time.Duration) (excelReceipt, error) {
	ctx, cancel := context.WithTimeout(ctx, deadline)
	defer cancel()
	if err := ctx.Err(); err != nil {
		return excelReceipt{}, fmt.Errorf("EXCEL_READER_CANCELLED: %w", err)
	}
	absoluteSource, err := filepath.Abs(source)
	if err != nil {
		return excelReceipt{}, fmt.Errorf("EXCEL_INPUT_PATH_INVALID")
	}
	cmd := exec.CommandContext(ctx, "/usr/bin/python3", "-I", "-B", entrypoint, absoluteSource, output)
	cmd.Dir = filepath.Dir(output)
	cmd.Env = []string{"PATH=/usr/bin:/bin", "LANG=C.UTF-8", "LC_ALL=C.UTF-8", "HOME=" + cmd.Dir, "TMPDIR=" + cmd.Dir}
	cmd.WaitDelay = 2 * time.Second
	stdout := &excelBoundedOutput{limit: 128 * 1024}
	cmd.Stdout = stdout
	cmd.Stderr = io.Discard
	err = cmd.Run()
	if ctx.Err() != nil {
		return excelReceipt{}, fmt.Errorf("EXCEL_READER_CANCELLED: %w", ctx.Err())
	}
	var result excelReceipt
	if stdout.overflow || json.Unmarshal(stdout.Bytes(), &result) != nil {
		return result, fmt.Errorf("EXCEL_READER_INVALID_RECEIPT")
	}
	if err != nil || result.Status != "NORMALIZED" {
		if result.Code == "NO_TABULAR_DATA_ROWS" {
			return result, fmt.Errorf("no non-empty worksheets with data rows: NO_TABULAR_DATA_ROWS")
		}
		if excelReaderCode.MatchString(result.Code) {
			return result, fmt.Errorf("EXCEL_INPUT_REJECTED: %s", result.Code)
		}
		return result, fmt.Errorf("EXCEL_READER_FAILED")
	}
	return result, nil
}

func validateExcelReceipt(output string, result excelReceipt) ([]string, int64, error) {
	if result.Schema != "weknora-excel-normalization.v1" || result.Status != "NORMALIZED" ||
		(result.Format != "XLS_OLE" && result.Format != "XLSX") || len(result.Sheets) == 0 || len(result.Sheets) > 256 {
		return nil, 0, fmt.Errorf("EXCEL_READER_INVALID_RECEIPT")
	}
	paths := make([]string, 0, len(result.Sheets))
	var totalRows, totalBytes int64
	for index, sheet := range result.Sheets {
		if sheet.Index != index {
			return nil, 0, fmt.Errorf("EXCEL_READER_INVALID_SHEET_INDEX")
		}
		switch sheet.Status {
		case "EMPTY_SHEET", "HEADER_ONLY_SHEET":
			if sheet.CSV != "" || sheet.DataRows != 0 || sheet.PopulatedRows < 0 || sheet.PopulatedRows > 1 ||
				(sheet.Status == "EMPTY_SHEET" && sheet.PopulatedRows != 0) ||
				(sheet.Status == "HEADER_ONLY_SHEET" && sheet.PopulatedRows != 1) {
				return nil, 0, fmt.Errorf("EXCEL_READER_INVALID_EMPTY_SHEET")
			}
		case "NORMALIZED":
			if sheet.CSV != fmt.Sprintf("sheet-%03d.csv", index) || sheet.DataRows < 0 || sheet.DataRows > 1000000 ||
				sheet.PopulatedRows != sheet.DataRows+1 || sheet.Columns < 1 || sheet.Columns > 2048 {
				return nil, 0, fmt.Errorf("EXCEL_READER_INVALID_CSV_RECEIPT")
			}
			path := filepath.Join(output, sheet.CSV)
			info, err := os.Lstat(path)
			if err != nil || !info.Mode().IsRegular() || info.Size() <= 0 {
				return nil, 0, fmt.Errorf("EXCEL_READER_INVALID_CSV_FILE")
			}
			totalBytes += info.Size()
			totalRows += sheet.DataRows
			if totalBytes > excelOutputLimit || totalRows > 10000000 {
				return nil, 0, fmt.Errorf("EXCEL_READER_OUTPUT_LIMIT")
			}
			paths = append(paths, path)
		default:
			return nil, 0, fmt.Errorf("EXCEL_READER_INVALID_SHEET_STATUS")
		}
	}
	if len(paths) == 0 {
		return nil, 0, fmt.Errorf("NO_TABULAR_DATA_ROWS")
	}
	return paths, totalRows, nil
}

func excelCSVSQL(tableName string, paths []string) string {
	literals := make([]string, 0, len(paths))
	for _, path := range paths {
		literals = append(literals, "'"+sqlSingleQuoteEscape(path)+"'")
	}
	// Explicit CSV dialect, strict input and all-varchar preserve quoted newlines,
	// leading zeros and empty strings. Only filenames from the private receipt enter SQL.
	return fmt.Sprintf(`CREATE TABLE "%s" AS SELECT * FROM read_csv([%s], union_by_name=true, header=true, all_varchar=true, delim=',', quote='"', escape='"', nullstr='', allow_quoted_nulls=false, ignore_errors=false, max_line_size=16777216)`,
		tableName, strings.Join(literals, ","))
}

func (t *DataAnalysisTool) loadNormalizedExcel(ctx context.Context, filename, tableName string) (*TableSchema, error) {
	if !excelTableName.MatchString(tableName) {
		return nil, fmt.Errorf("EXCEL_TABLE_IDENTIFIER_INVALID")
	}
	if t.loadedTables[tableName] {
		return t.LoadFromTable(ctx, tableName)
	}
	select {
	case excelReaderSlots <- struct{}{}:
		defer func() { <-excelReaderSlots }()
	case <-ctx.Done():
		return nil, fmt.Errorf("EXCEL_READER_WAIT_CANCELLED: %w", ctx.Err())
	}
	private, err := os.MkdirTemp("", "weknora-excel-")
	if err != nil {
		return nil, fmt.Errorf("EXCEL_PRIVATE_WORKSPACE_UNAVAILABLE")
	}
	defer os.RemoveAll(private)
	output := filepath.Join(private, "normalized")
	result, err := runExcelReader(ctx, filename, output, excelReaderEntrypoint, excelReaderDeadline)
	if err != nil {
		if hasLegacyXLSContainer(filename) {
			return nil, fmt.Errorf("legacy binary .xls rejected; save a valid .xlsx or .csv: %w", err)
		}
		return nil, err
	}
	paths, expectedRows, err := validateExcelReceipt(output, result)
	if err != nil {
		return nil, err
	}
	tx, err := t.db.BeginTx(ctx, nil)
	if err != nil {
		return nil, fmt.Errorf("EXCEL_NORMALIZED_TRANSACTION_FAILED")
	}
	defer tx.Rollback()
	if _, err = tx.ExecContext(ctx, excelCSVSQL(tableName, paths)); err != nil {
		return nil, fmt.Errorf("EXCEL_NORMALIZED_TABLE_LOAD_FAILED")
	}
	var actualRows int64
	if err = tx.QueryRowContext(ctx, fmt.Sprintf(`SELECT COUNT(*) FROM "%s"`, tableName)).Scan(&actualRows); err != nil || actualRows != expectedRows {
		return nil, fmt.Errorf("EXCEL_NORMALIZED_ROW_COUNT_MISMATCH")
	}
	if err = tx.Commit(); err != nil {
		return nil, fmt.Errorf("EXCEL_NORMALIZED_COMMIT_FAILED")
	}
	// Only successful creation is cached. An invalid workbook must not poison a
	// corrected-input retry with the same table identity.
	t.recordCreatedTable(tableName)
	t.markTableLoaded(tableName)
	return t.LoadFromTable(ctx, tableName)
}
