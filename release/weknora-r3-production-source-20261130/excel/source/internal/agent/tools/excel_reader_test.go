package tools

import (
	"context"
	"crypto/sha256"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/Tencent/WeKnora/internal/types"
)

func TestExcelReaderLegacyBIFFThroughNativeLoader(t *testing.T) {
	path := "testdata/excel-repair/legacy.xls"
	before, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	db := newTestDuckDB(t)
	tool := &DataAnalysisTool{db: db, sessionID: "legacy"}
	schema, err := tool.LoadFromExcel(context.Background(), path, "legacy")
	if err != nil {
		t.Fatal(err)
	}
	if schema.RowCount != 2 {
		t.Fatalf("rows = %d", schema.RowCount)
	}
	var value, sheet string
	if err := db.QueryRow(`SELECT "编号", __sheet_name FROM legacy WHERE "数额"='123'`).Scan(&value, &sheet); err != nil {
		t.Fatal(err)
	}
	if value != "00012" || sheet != "旧版表" {
		t.Fatalf("lost string/sheet: %q %q", value, sheet)
	}
	after, err := os.ReadFile(path)
	if err != nil || sha256.Sum256(before) != sha256.Sum256(after) {
		t.Fatal("input changed")
	}
}

func TestExcelReaderBlankCoverAllFifteenSheets(t *testing.T) {
	db := newTestDuckDB(t)
	tool := &DataAnalysisTool{db: db, sessionID: "fifteen"}
	schema, err := tool.LoadFromExcel(context.Background(), "testdata/excel-repair/fifteen.xlsx", "fifteen")
	if err != nil {
		t.Fatal(err)
	}
	if schema.RowCount != 28 {
		t.Fatalf("row gaps or worksheets lost: %d", schema.RowCount)
	}
	var sheets int
	if err := db.QueryRow(`SELECT COUNT(DISTINCT __sheet_name) FROM fifteen`).Scan(&sheets); err != nil || sheets != 14 {
		t.Fatalf("sheets=%d err=%v", sheets, err)
	}
}

func TestExcelReaderCorruptInputThenCorrectedRetry(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("TMPDIR", dir)
	path := filepath.Join(dir, "input.xlsx")
	if err := os.WriteFile(path, []byte(strings.Repeat("x", 165)), 0600); err != nil {
		t.Fatal(err)
	}
	tool := &DataAnalysisTool{db: newTestDuckDB(t), sessionID: "retry"}
	_, err := tool.LoadFromExcel(context.Background(), path, "fixed")
	if err == nil || !strings.Contains(err.Error(), "UNRECOGNIZED_EXCEL_CONTENT") {
		t.Fatalf("corrupt accepted: %v", err)
	}
	if len(tool.createdTables) != 0 {
		t.Fatal("failed creation cached")
	}
	left, _ := filepath.Glob(filepath.Join(dir, "weknora-excel-*"))
	if len(left) != 0 {
		t.Fatal("private output leaked")
	}
	writeWorkbook(t, path, map[string][][]any{"Data": {{"code", "text"}, {"00012", "a,b\n\"quoted\""}}}, []string{"Data"})
	schema, err := tool.LoadFromExcel(context.Background(), path, "fixed")
	if err != nil || schema.RowCount != 1 {
		t.Fatalf("retry: %v", err)
	}
	var code, text string
	if err := tool.db.QueryRow(`SELECT code, text FROM fixed`).Scan(&code, &text); err != nil {
		t.Fatal(err)
	}
	if code != "00012" || text != "a,b\n\"quoted\"" {
		t.Fatal("CSV text changed")
	}
	left, _ = filepath.Glob(filepath.Join(dir, "weknora-excel-*"))
	if len(left) != 0 {
		t.Fatal("success output leaked")
	}
}

func TestExcelReaderEmptyFileFails(t *testing.T) {
	path := filepath.Join(t.TempDir(), "empty.xlsx")
	if err := os.WriteFile(path, nil, 0600); err != nil {
		t.Fatal(err)
	}
	tool := &DataAnalysisTool{db: newTestDuckDB(t)}
	if _, err := tool.LoadFromExcel(context.Background(), path, "empty"); err == nil || !strings.Contains(err.Error(), "EMPTY_FILE") {
		t.Fatalf("%v", err)
	}
}

func TestExcelReaderDeadlineAndCredentialsIsolation(t *testing.T) {
	dir := t.TempDir()
	script := filepath.Join(dir, "child.py")
	t.Setenv("EXCEL_TEST_CREDENTIAL", "must-not-be-inherited")
	code := "import os,json,time\nassert 'EXCEL_TEST_CREDENTIAL' not in os.environ\nprint(json.dumps({'status':'FAILED','error_code':'SAFE_TEST'}),flush=True)\ntime.sleep(10)\n"
	if err := os.WriteFile(script, []byte(code), 0600); err != nil {
		t.Fatal(err)
	}
	started := time.Now()
	_, err := runExcelReader(context.Background(), "/unused", filepath.Join(dir, "out"), script, 100*time.Millisecond)
	if !errors.Is(err, context.DeadlineExceeded) || time.Since(started) > 3*time.Second {
		t.Fatalf("deadline: %v", err)
	}
	code = "import os,json\nassert 'EXCEL_TEST_CREDENTIAL' not in os.environ\nprint(json.dumps({'status':'FAILED','error_code':'SAFE_TEST'}))\n"
	if err := os.WriteFile(script, []byte(code), 0600); err != nil {
		t.Fatal(err)
	}
	_, err = runExcelReader(context.Background(), "/unused", filepath.Join(dir, "out"), script, time.Second)
	if err == nil || err.Error() != "EXCEL_INPUT_REJECTED: SAFE_TEST" {
		t.Fatalf("isolation: %v", err)
	}
}

func TestExcelReaderSlotWaitCancellation(t *testing.T) {
	excelReaderSlots <- struct{}{}
	excelReaderSlots <- struct{}{}
	defer func() { <-excelReaderSlots; <-excelReaderSlots }()
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Millisecond)
	defer cancel()
	tool := &DataAnalysisTool{}
	_, err := tool.LoadFromExcel(ctx, "/unused", "cancelled")
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("%v", err)
	}
}

func TestExcelReaderRejectsTraversalAndSymlinkReceipt(t *testing.T) {
	dir := t.TempDir()
	r := excelReceipt{Schema: "weknora-excel-normalization.v1", Status: "NORMALIZED", Format: "XLSX", Sheets: []excelSheetReceipt{{Index: 0, Status: "NORMALIZED", CSV: "../escape.csv", DataRows: 1, PopulatedRows: 2, Columns: 1}}}
	if _, _, err := validateExcelReceipt(dir, r); err == nil {
		t.Fatal("traversal accepted")
	}
	r.Sheets[0].CSV = "sheet-000.csv"
	if err := os.Symlink("/etc/passwd", filepath.Join(dir, "sheet-000.csv")); err != nil {
		t.Fatal(err)
	}
	if _, _, err := validateExcelReceipt(dir, r); err == nil {
		t.Fatal("symlink accepted")
	}
}

func TestExcelReaderOverflowAndErrorRedaction(t *testing.T) {
	dir := t.TempDir()
	script := filepath.Join(dir, "child.py")
	for _, code := range []string{
		"print('x'*140000)",
		`import json; print(json.dumps({'status':'FAILED','error_code':'/private/customer-data.xlsx'}))`,
	} {
		if err := os.WriteFile(script, []byte(code), 0600); err != nil {
			t.Fatal(err)
		}
		_, err := runExcelReader(context.Background(), "/unused", filepath.Join(dir, "out"), script, time.Second)
		if err == nil || strings.Contains(err.Error(), "customer-data") {
			t.Fatalf("unsafe error: %v", err)
		}
	}
}

type excelZeroReader struct{}

func (excelZeroReader) Read(p []byte) (int, error) { clear(p); return len(p), nil }

func TestMaterializeExcelInputBoundAndCleanup(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("TMPDIR", dir)
	fs := &fakeFileService{readers: map[string]func() (io.ReadCloser, error){"large": func() (io.ReadCloser, error) {
		return io.NopCloser(io.LimitReader(excelZeroReader{}, excelInputLimit+2)), nil
	}}}
	tool := &DataAnalysisTool{fileService: fs}
	_, cleanup, err := tool.materializeKnowledgeFile(context.Background(), &types.Knowledge{ID: "bound", FileType: "xls", FilePath: "large"})
	cleanup()
	if err == nil || err.Error() != "EXCEL_INPUT_SIZE_LIMIT" {
		t.Fatalf("bound: %v", err)
	}
	entries, err := os.ReadDir(dir)
	if err != nil || len(entries) != 0 {
		t.Fatalf("temp leaked: %v", err)
	}
}

func TestExcelReaderSyntheticColumnCollision(t *testing.T) {
	path := filepath.Join(t.TempDir(), "columns.xlsx")
	writeWorkbook(t, path, map[string][][]any{"Data": {{"A", "a", "__sheet_name", ""}, {"1", "2", "original", "tail"}}}, []string{"Data"})
	tool := &DataAnalysisTool{db: newTestDuckDB(t)}
	schema, err := tool.LoadFromExcel(context.Background(), path, "columns")
	if err != nil || len(schema.Columns) != 5 {
		t.Fatalf("columns: %v", err)
	}
	var value, sheet string
	if err := tool.db.QueryRow(fmt.Sprintf(`SELECT "%s", "%s" FROM columns`, "__sheet_name_1", "__sheet_name")).Scan(&value, &sheet); err != nil {
		t.Fatal(err)
	}
	if value != "original" || sheet != "Data" {
		t.Fatal("synthetic column overwrote data")
	}
}
