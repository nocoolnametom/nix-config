{
  lib,
  python3,
  runCommand,
  journal-evidence-src ? ../journal-evidence/journal_evidence.py,
}:
runCommand "failure-report"
  {
    meta = {
      description = "Reports failed systemd units to a private ntfy topic, and turns the reports into cards and a morning note";
      license = lib.licenses.mit;
      platforms = lib.platforms.linux;
      mainProgram = "failure-report";
    };
  }
  ''
    mkdir -p $out/bin $out/lib
    cp ${./failure_report.py} $out/lib/failure_report.py
    cp ${journal-evidence-src} $out/lib/journal_evidence.py
    printf '#!%s -I\nimport sys\nsys.path.insert(0, "%s")\nimport failure_report\nsys.exit(failure_report.main())\n' \
      ${python3.interpreter} $out/lib > $out/bin/failure-report
    chmod +x $out/bin/failure-report
  ''
