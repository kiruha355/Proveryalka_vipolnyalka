import { useEffect, useRef, useState } from "react";
import { ApiError } from "../../api/http";
import type { Generation, TestRun } from "../contract";
import { isTerminalTestRun } from "../contract";
import { testsProvenance } from "../manifest";
import { codegenErrorMessage, newActionKey, type CodegenProvider } from "../provider";
import { useRunPolling } from "../useRunPolling";
import { RepositoryComparison } from "./RepositoryComparison";
import { TestResultsPanel } from "./TestResultsPanel";

/** Запуск тестов проекта и сравнение с репозиторием. Показывается, только когда на сервере работает Docker. */
export function SandboxPanel({ provider, generation, runnable }: {
  provider: CodegenProvider;
  generation: Generation;
  runnable: boolean;
}) {
  const [test, setTest] = useState<TestRun | null>(null);
  const [testError, setTestError] = useState<string | null>(null);
  const [testBusy, setTestBusy] = useState(false);
  const [log, setLog] = useState<{ runId: string; text: string | null; error: string | null } | null>(null);
  const alive = useRef(true);
  const testKey = useRef<string | null>(null);
  const localRun = useRef(false);
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
    };
  }, []);
  useEffect(() => {
    const ac = new AbortController();
    provider
      .listTestRuns(generation.generation_id, ac.signal)
      .then((r) => {
        if (!ac.signal.aborted && !localRun.current) setTest(r.at(-1) ?? null);
      })
      .catch((e) => {
        if (!ac.signal.aborted && !localRun.current) setTestError(codegenErrorMessage(e));
      });
    return () => ac.abort();
  }, [provider, generation.generation_id]);
  const pollError = useRunPolling(provider, test, setTest, testBusy);
  const visibleLog = log && log.runId === test?.test_run_id ? log : null;
  const loadingLogId = visibleLog?.text === null && visibleLog.error === null ? visibleLog.runId : null;
  useEffect(() => {
    if (!loadingLogId) return;
    const controller = new AbortController();
    const { signal } = controller;
    provider.getTestLog(loadingLogId, signal).then(
      (text) => {
        if (!signal.aborted) setLog({ runId: loadingLogId, text, error: null });
      },
      (cause) => {
        if (!signal.aborted) setLog({ runId: loadingLogId, text: null, error: codegenErrorMessage(cause) });
      },
    );
    return () => controller.abort();
  }, [provider, loadingLogId]);
  const action = async (fn: () => Promise<TestRun>) => {
    setTestBusy(true);
    setTestError(null);
    setLog(null);
    try {
      const t = await fn();
      if (alive.current) {
        localRun.current = true;
        setTestError(null);
        setTest(t);
        testKey.current = null;
      }
    } catch (e) {
      if (alive.current) {
        setTestError(codegenErrorMessage(e));
        if (e instanceof ApiError) testKey.current = null;
      }
    } finally {
      if (alive.current) setTestBusy(false);
    }
  };
  return (
    <div className="pv-tests-area">
      <div className="pv-files__bar">
        <button
          className="pv-button"
          disabled={
            !runnable ||
            testBusy ||
            (!!test && !isTerminalTestRun(test))
          }
          onClick={() => {
            testKey.current ??= newActionKey("tests");
            return action(() =>
              provider.startTestRun(
                generation.generation_id,
                testKey.current!,
              ),
            );
          }}
        >
          Запустить тесты
        </button>
        {test && !isTerminalTestRun(test) && (
          <button
            className="pv-button"
            disabled={testBusy || test.cancel_requested}
            onClick={() =>
              action(() => provider.cancelTestRun(test.test_run_id))
            }
          >
            {test.cancel_requested
              ? "Отмена запрошена"
              : "Отменить тесты"}
          </button>
        )}
        {test && (
          <button
            className="pv-button"
            disabled={testBusy}
            onClick={() =>
              action(() => provider.getTestRun(test.test_run_id))
            }
          >
            Обновить тесты
          </button>
        )}
        {test?.log_available && (
          <button
            className="pv-button"
            disabled={testBusy || !!loadingLogId}
            onClick={() => setLog({ runId: test.test_run_id, text: null, error: null })}
          >
            {loadingLogId ? "Загрузка журнала…" : "Журнал pytest"}
          </button>
        )}
      </div>
      {testError && <p role="alert">{testError}</p>}
      {pollError && <p role="status">{pollError}</p>}
      {provider.comparisons && (
        <RepositoryComparison
          provider={provider}
          comparisons={provider.comparisons}
          generation={generation}
          disabledReason={runnable ? null : "Проект не прошёл проверку целостности."}
        />
      )}
      <TestResultsPanel
        tests={test}
        provenance={testsProvenance(test, generation)}
      />
      {visibleLog?.error && <p role="alert">Журнал pytest. {visibleLog.error}</p>}
      {visibleLog?.text != null && (
        <pre className="pv-test-log">
          {visibleLog.text}
          {test?.log_truncated ? "\n[журнал сокращён сервером]" : ""}
        </pre>
      )}
    </div>
  );
}
