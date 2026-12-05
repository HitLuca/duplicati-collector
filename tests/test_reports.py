import json
from pathlib import Path

from app.reports import parse_payload

FIXTURES = Path(__file__).parent / "fixtures"


def test_parse_json_report():
    body = (FIXTURES / "report_success.json").read_bytes()
    fields = parse_payload("application/json", body)
    assert fields["machine"] == "nas"
    assert fields["job"] == "photos"
    assert fields["operation"] == "Backup"
    assert fields["result"] == "Success"
    assert fields["duration"] == "00:12:34"
    assert fields["uploaded"] == 1234567890
    assert fields["examined"] == 9876543210


def test_parse_form_report():
    body = (FIXTURES / "report_error.form").read_bytes()
    fields = parse_payload("application/x-www-form-urlencoded", body)
    assert fields["machine"] == "nas"
    assert fields["job"] == "photos"
    assert fields["result"] == "Error"
    assert fields["message"] == "The backup failed: disk full"
    assert fields["details"] == ""


def test_parse_details_from_log_lines():
    # Duplicati 2.4.1.1 sends no Data.Errors list; the failure is in top-level LogLines.
    body = json.dumps({
        "Data": {"ParsedResult": "Fatal", "ErrorsActualLength": 1},
        "LogLines": [
            ("2026-11-28 12:49:26 +01 - [Error-Duplicati.Library.Main.Controller-FailedOperation]: "
             "The operation Backup has failed\n"
             "System.Net.Sockets.SocketException (0xFFFDFFFF): Name or service not known\n"
             "   at Renci.SshNet.Abstractions.SocketAbstraction.ConnectAsync(Socket socket)\n"),
            ("2026-11-28 12:49:20 +01 - [Information-Duplicati.Library.Main.Controller-"
             "StartingOperation]: starting"),
        ],
        # Duplicates the log message and adds a stack trace: deduped and trimmed.
        "Exception": ("System.Net.Sockets.SocketException (0xFFFDFFFF): Name or service not known\n"
                      "   at Renci.SshNet.Abstractions.SocketAbstraction.ConnectAsync(Socket socket)\n"),
    }).encode()
    fields = parse_payload("application/json", body)
    assert fields["details"] == (
        "Error: The operation Backup has failed — "
        "System.Net.Sockets.SocketException (0xFFFDFFFF): Name or service not known"
    )


def test_parse_error_details_from_data():
    # Real reports carry what went wrong in Data.Errors/Data.Warnings + Exception.
    body = json.dumps({
        "Data": {
            "ParsedResult": "Error",
            "Errors": [{"Message": "disk full", "Type": "Error"}, "plain string error"],
            "Warnings": [{"Message": "file locked: /tmp/x"}],
        },
        "Exception": {"Message": "fatal crash"},
    }).encode()
    fields = parse_payload("application/json", body)
    assert fields["details"] == "disk full\nplain string error\nfile locked: /tmp/x\nfatal crash"


def test_parse_garbage_never_raises():
    fields = parse_payload("application/json", b"not json at all")
    assert fields["result"] is None
    fields = parse_payload("text/plain", b"\xff\xfe binary junk")
    assert fields["machine"] is None


def test_parse_real_duplicati_shape():
    # Real reports nest template vars in Extra and results in Data.
    body = json.dumps({
        "Data": {
            "MainOperation": "Backup",
            "ParsedResult": "Warning",
            "Duration": "00:00:01.5",
            "SizeOfExaminedFiles": 42,
            "BackendStatistics": {"BytesUploaded": 7, "BackupListCount": 3},
        },
        "Extra": {
            "OperationName": "Backup",
            "backup-name": "documents -> nas",
            "machine-name": "rpi",
        },
        "LogLines": [],
        "Exception": None,
    }).encode()
    fields = parse_payload("application/json", body)
    assert fields["machine"] == "rpi"
    assert fields["job"] == "documents -> nas"
    assert fields["result"] == "Warning"
    assert fields["duration"] == "00:00:01.5"
    assert fields["examined"] == 42
    assert fields["uploaded"] == 7
    assert fields["versions"] == 3


def test_parse_live_status_shape():
    # Live progress reports (--http-report-status-url) identify the job in `metadata`.
    body = json.dumps({
        "operation": "Backup",
        "status": "Progress",
        "metadata": {"machineName": "rpi", "backupName": "documents -> nas"},
        "progress": {"phase": "Backup_ProcessingFiles", "progress": 0.3},
    }).encode()
    fields = parse_payload("application/json", body)
    assert fields["machine"] == "rpi"
    assert fields["job"] == "documents -> nas"
    assert fields["operation"] == "Backup"
