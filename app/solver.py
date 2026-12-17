from __future__ import annotations

import inspect
import json
import math
import re
import shlex
import subprocess
import unicodedata
from pathlib import Path
from tempfile import TemporaryDirectory
from time import sleep
from typing import Callable

import httpx

from app import knowledge, vision
from app.config import build_solver_env
from app.db import normalize_text


_SYSTEM_PROMPT = knowledge.DEFAULT_SYSTEM_PROMPT
_LLM_MAX_ATTEMPTS = 3
_LLM_RETRY_BACKOFF = (1.5, 3.0)
_LLM_PER_ATTEMPT_TIMEOUT_CAP = 45.0
_RETRYABLE_HTTP_STATUS = {408, 429, 500, 502, 503, 504}
_CHOICE_TYPES = {"single", "multiple", "judge"}
_JUDGMENTS = {
    "对": "对", "正确": "对", "是": "对", "true": "对", "√": "对",
    "错": "错", "错误": "错", "否": "错", "false": "错", "×": "错",
}


class SolverTransientError(RuntimeError):
    pass


def _proxy_url(network_cfg: dict) -> str:
    proxy = (network_cfg.get("proxy_url") or "").strip()
    if not proxy:
        raise ValueError("自定义代理模式必须填写代理地址（proxy_url）")
    return proxy


def build_httpx_client(network_cfg: dict, timeout_sec: float) -> httpx.Client:
    mode = network_cfg.get("mode", "system")
    if mode == "direct":
        return httpx.Client(timeout=timeout_sec, trust_env=False, proxy=None)
    if mode == "system":
        return httpx.Client(timeout=timeout_sec, trust_env=True)
    if mode == "custom":
        return httpx.Client(timeout=timeout_sec, trust_env=False, proxy=_proxy_url(network_cfg))
    raise ValueError(f"不支持的解题代理模式：{mode}")


def _key(text: str) -> str:
    return normalize_text(unicodedata.normalize("NFKC", text))


def _parse_json(raw: object) -> dict:
    if isinstance(raw, dict) and "answers" in raw:
        return raw
    if isinstance(raw, str):
        decoder = json.JSONDecoder()
        for match in re.finditer(r"\{", raw):
            try:
                value, _ = decoder.raw_decode(raw, match.start())
            except json.JSONDecodeError:
                continue
            if isinstance(value, dict) and "answers" in value:
                return value
    raise RuntimeError("解题响应未包含带有 answers 的 JSON 对象")


def _command(value: str, field: str) -> list[str]:
    value = (value or "").strip()
    if not value:
        raise ValueError(f"请填写 Agent 命令（{field}）")
    if Path(value).is_file():
        return [value]
    try:
        return shlex.split(value)
    except ValueError as exc:
        raise ValueError(f"Agent 命令格式不正确（{field}）") from exc


def _answers(question: dict, raw: object) -> tuple[list[str], list[str]]:
    if not isinstance(raw, list) or not raw:
        raise RuntimeError("解题返回的答案为空或格式不正确")
    answers: list[str] = []
    for item in raw:
        if isinstance(item, bool):
            answers.append("对" if item else "错")
        elif isinstance(item, (int, float)):
            answers.append(str(item))
        elif isinstance(item, str) and item.strip():
            answers.append(item.strip())
        else:
            raise RuntimeError("解题返回的答案为空或格式不正确")
    q_type = question["q_type"]
    if q_type == "fill_blank":
        if len(answers) != question["blank_count"]:
            raise RuntimeError("解题返回的答案数量与空位数不一致")
        return answers, answers.copy()
    if q_type not in _CHOICE_TYPES:
        raise RuntimeError(f"无法处理题型：{q_type}")
    if q_type != "multiple" and len(answers) != 1:
        raise RuntimeError("单选题或判断题必须返回一个答案")

    options = question.get("options", [])
    labels = {_key(opt["label"]): opt for opt in options}
    texts = {_key(opt["text"]): opt for opt in options}
    resolved: dict[str, str] = {}
    for answer in answers:
        key = _key(answer)
        option = labels.get(key) or labels.get(key.rstrip(".、:．）)")) or texts.get(key)
        if q_type == "judge" and option is None and key in _JUDGMENTS:
            judgment = _JUDGMENTS[key]
            option = next(
                (opt for opt in options if _JUDGMENTS.get(_key(opt["text"])) == judgment),
                None,
            )
            if not options:
                resolved[judgment] = judgment
                continue
        if option is None:
            raise RuntimeError("解题返回的答案无法匹配当前题目的选项")
        resolved[option["label"]] = option["text"]
    return list(resolved), list(resolved.values())


class QuestionSolver:
    def __init__(self, db, bus) -> None:
        self.db = db
        self.bus = bus

    def solve(
        self, question: dict, cfg: dict, use_bank: bool = True, *,
        capture_images: Callable[[], list[dict]] | None = None,
    ) -> dict:
        allow_unverified = cfg.get("quiz", {}).get("use_unverified_bank", False)
        question_fields = {
            "q_type": question["q_type"],
            "stem": question["stem"],
            "options": question.get("options", []),
        }
        if use_bank:
            row = self.db.find_question(**question_fields, verified_only=not allow_unverified)
            if row is not None:
                answers = row["answers"]
                if question["q_type"] in _CHOICE_TYPES and row.get("answer_texts"):
                    current = {_key(opt["text"]): opt["label"] for opt in question_fields["options"]}
                    mapped = [current.get(_key(item)) for item in row["answer_texts"]]
                    if all(mapped):
                        answers = mapped
                return self._result(
                    question,
                    {
                        "answers": answers,
                        "reasoning": row.get("explanation", ""),
                        "confidence": float(row.get("verified", False)),
                    },
                    "bank",
                )

        solver_cfg = cfg.get("solver", {})
        result = None
        llm_question = question
        if capture_images is not None:
            try:
                if solver_cfg.get("vision", {}).get("enabled") is True:
                    enhanced = vision.enhance_or_solve(question, capture_images(), cfg, self.bus)
                    if enhanced.get("status") == "direct":
                        result = self._result(question, enhanced, "vision_api")
                    elif enhanced.get("status") == "transcribed":
                        llm_question = self._with_transcription(question, enhanced)
                else:
                    vision.warn_fallback(self.bus, "视觉辅助未启用")
            except Exception:
                vision.warn_fallback(self.bus, "视觉截图或答案无法使用")
        system_prompt, context = _SYSTEM_PROMPT, ""
        if result is None:
            try:
                prepared = knowledge.build_solver_context(self.db, question, cfg, self.bus)
                prepared_prompt, prepared_context = prepared["system_prompt"], prepared["context"]
                if not isinstance(prepared_prompt, str) or not isinstance(prepared_context, str):
                    raise TypeError("Invalid knowledge context")
                system_prompt, context = prepared_prompt, prepared_context
            except Exception as exc:
                knowledge.warn_fallback(self.bus, exc)
        if result is None and llm_question is not question:
            try:
                result = self._solve_text(
                    llm_question, solver_cfg, original_question=question, system_prompt=system_prompt, context=context,
                )
            except Exception:
                vision.warn_fallback(self.bus, "转写文本解题未成功")
        if result is None:
            result = self._solve_text(question, solver_cfg, system_prompt=system_prompt, context=context)

        if use_bank and allow_unverified:
            self.db.upsert_question(
                **question_fields,
                answers=result["answers"],
                answer_texts=result["answer_texts"],
                explanation=result["reasoning"],
                source=result["source"],
                verified=False,
                node_name=question.get("node_name", ""),
                course_key=question.get("course_key", ""),
            )
        return result

    @staticmethod
    def _with_transcription(question: dict, enhanced: dict) -> dict:
        llm_question = dict(question)
        if stem := enhanced["stem_latex"]:
            llm_question["stem"] = f"{question['stem']}\n[图片转写] {stem}"
        option_texts = enhanced["option_texts"]
        llm_question["options"] = [
            {**option, "text": f"{option['text']}\n[图片转写] {option_texts[option['label']]}"}
            if option["label"] in option_texts else dict(option)
            for option in question.get("options", [])
        ]
        return llm_question

    def _solve_text(
        self, question: dict, solver_cfg: dict, *, original_question: dict | None = None,
        system_prompt: str = _SYSTEM_PROMPT, context: str = "",
    ) -> dict:
        network_cfg = solver_cfg.get("network", {})
        timeout = float(solver_cfg.get("timeout_sec", 60))
        payload_question = {**question, "knowledge_context": context} if context else question
        question_json = json.dumps(payload_question, ensure_ascii=False)
        prompt = f"{system_prompt}\n\n题目：\n{question_json}"
        channel = solver_cfg.get("channel", "llm_api")
        try:
            if channel == "llm_api":
                source = channel
                raw = self._call_with_prompt(
                    self._llm_api_with_retry, solver_cfg.get("llm_api", {}), network_cfg, timeout,
                    question_json, system_prompt=system_prompt,
                )
            elif channel == "agent":
                agent_cfg = solver_cfg.get("agent", {})
                preset = agent_cfg.get("preset", "codex_cli")
                source = f"agent:{preset}"
                raw = self._agent(agent_cfg, preset, network_cfg, timeout, payload_question, prompt)
            else:
                raise ValueError(f"不支持的解题通道：{channel}")
            payload = _parse_json(raw)
            if original_question is None:
                return self._result(question, payload, source)
            try:
                return self._result(original_question, payload, source)
            except RuntimeError:
                answers, _ = _answers(question, payload.get("answers"))
                return self._result(original_question, {**payload, "answers": answers}, source)
        except httpx.HTTPStatusError as exc:
            raise RuntimeError(f"解题请求失败，HTTP 状态码 {exc.response.status_code}") from exc
        except (httpx.TimeoutException, subprocess.TimeoutExpired) as exc:
            raise SolverTransientError(f"解题超时（{timeout:g} 秒）") from exc
        except httpx.RequestError as exc:
            raise SolverTransientError(f"无法连接或启动解题服务（{type(exc).__name__}）") from exc
        except OSError as exc:
            raise RuntimeError(f"无法连接或启动解题服务（{type(exc).__name__}）") from exc
        except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
            raise RuntimeError("解题服务返回的响应格式不正确") from exc

    @staticmethod
    def _result(question: dict, payload: dict, source: str) -> dict:
        answers, texts = _answers(question, payload.get("answers"))
        confidence = payload.get("confidence", 0.0)
        if not isinstance(confidence, (int, float)) or not math.isfinite(confidence):
            confidence = 0.0
        return {
            "answers": answers,
            "answer_texts": texts,
            "confidence": float(min(1.0, max(0.0, confidence))),
            "reasoning": str(payload.get("reasoning") or ""),
            "source": source,
        }

    @staticmethod
    def _call_with_prompt(method, *args, system_prompt: str | None):
        if system_prompt and system_prompt != _SYSTEM_PROMPT:
            try:
                parameter = inspect.signature(method, follow_wrapped=False).parameters.get("system_prompt")
            except (TypeError, ValueError):
                parameter = None
            if parameter is not None and parameter.kind in {
                inspect.Parameter.KEYWORD_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD,
            }:
                return method(*args, system_prompt=system_prompt)
        return method(*args)

    def _llm_api_with_retry(
        self, cfg: dict, network: dict, timeout: float, question_json: str, *, system_prompt: str | None = None,
    ) -> str:
        attempt_timeout = min(timeout, _LLM_PER_ATTEMPT_TIMEOUT_CAP)
        for attempt in range(1, _LLM_MAX_ATTEMPTS + 1):
            try:
                return self._call_with_prompt(
                    self._llm_api, cfg, network, attempt_timeout, question_json, system_prompt=system_prompt,
                )
            except (httpx.HTTPStatusError, httpx.RequestError) as exc:
                if isinstance(exc, httpx.HTTPStatusError):
                    status = exc.response.status_code
                    if status not in _RETRYABLE_HTTP_STATUS:
                        raise
                    reason = f"解题请求失败，HTTP 状态码 {status}"
                elif isinstance(exc, httpx.TimeoutException):
                    reason = f"解题超时（{attempt_timeout:g} 秒）"
                else:
                    reason = f"无法连接或启动解题服务（{type(exc).__name__}）"

                if attempt == _LLM_MAX_ATTEMPTS:
                    raise SolverTransientError(reason) from exc
                delay = _LLM_RETRY_BACKOFF[attempt - 1]
                self.bus.log(
                    "WARN", "solver",
                    f"解题请求暂未成功（{reason}），{delay:g} 秒后第 {attempt + 1}/{_LLM_MAX_ATTEMPTS} 次重试",
                )
                sleep(delay)

    @staticmethod
    def _llm_api(
        cfg: dict, network: dict, timeout: float, question_json: str, *, system_prompt: str | None = None,
    ) -> str:
        fields = {key: (cfg.get(key) or "").strip() for key in ("base_url", "api_key", "model")}
        missing = [key for key, val in fields.items() if not val]
        if missing:
            raise ValueError(f"请填写 LLM API 配置：{', '.join(missing)}")
        with build_httpx_client(network, timeout) as client:
            payload = {
                "model": fields["model"],
                "messages": [
                    {"role": "system", "content": system_prompt or _SYSTEM_PROMPT},
                    {"role": "user", "content": question_json},
                ],
            }
            model_lower = fields["model"].lower()
            if not any(tag in model_lower for tag in ("reasoner", "-r1", "v4", "flash", "o1", "o3")):
                payload["temperature"] = cfg.get("temperature", 0.1)
            effort = (cfg.get("reasoning_effort") or "").strip().lower()
            if effort in {"none", "minimal", "low", "medium", "high"}:
                payload["reasoning_effort"] = effort
            response = client.post(
                f"{fields['base_url'].rstrip('/')}/chat/completions",
                headers={"Authorization": f"Bearer {fields['api_key']}"},
                json=payload,
            )
            if response.status_code == 400 and "reasoning_effort" in payload:
                # Fallback gracefully if a third-party OpenAI-compatible provider rejects reasoning_effort
                payload.pop("reasoning_effort", None)
                response = client.post(
                    f"{fields['base_url'].rstrip('/')}/chat/completions",
                    headers={"Authorization": f"Bearer {fields['api_key']}"},
                    json=payload,
                )
            response.raise_for_status()
            return response.json()["choices"][0]["message"]["content"]

    @staticmethod
    def _agent(cfg: dict, preset: str, network: dict, timeout: float, question: dict, prompt: str):
        if preset == "http_webhook":
            url = (cfg.get("webhook_url") or "").strip()
            if not url:
                raise ValueError("请填写 Agent Webhook 地址（webhook_url）")
            token = (cfg.get("webhook_token") or "").strip()
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            with build_httpx_client(network, timeout) as client:
                response = client.post(url, json={"question": question, "prompt": prompt}, headers=headers)
                response.raise_for_status()
                return response.json()

        if preset not in {"agy_cli", "codex_cli", "dsh_cli", "custom_cli"}:
            raise ValueError(f"不支持的 Agent 预设：{preset}")
        if network.get("mode") == "custom":
            _proxy_url(network)
        env = build_solver_env(network)
        try:
            import certifi

            env.setdefault("SSL_CERT_FILE", certifi.where())
        except Exception:
            pass
        if preset == "agy_cli":
            cmd = (cfg.get("agy_cmd") or "agy").strip()
            model = (cfg.get("agy_model") or "").strip()
            args = [cmd, "--disable-slash-commands"]
            if model:
                args.extend(["--model", model])
            args.extend(["-p", prompt])
            return QuestionSolver._run_cli(args, "", env, timeout)
        if preset == "codex_cli":
            cmd = (cfg.get("codex_cmd") or "codex").strip()
            model = (cfg.get("codex_model") or "").strip()
            with TemporaryDirectory(prefix="quiz-codex-") as folder:
                output = Path(folder) / "answer.json"
                args = [
                    cmd, "exec", "--ignore-user-config", "--skip-git-repo-check",
                    "--ephemeral", "--sandbox", "read-only",
                    "-c", 'model_reasoning_effort="low"',
                    "--output-last-message", str(output),
                ]
                if model:
                    args.extend(["-m", model])
                stdout = QuestionSolver._run_cli([*args, "-"], prompt, env, timeout)
                if output.is_file():
                    try:
                        return _parse_json(output.read_text(encoding="utf-8-sig"))
                    except RuntimeError:
                        pass
                return stdout
        if preset == "dsh_cli":
            base_args = _command(cfg.get("dsh_cmd", "dsh"), "dsh_cmd")
            if len(base_args) == 1 and base_args[0].lower().endswith(("dsh", "dsh.cmd", "dsh.exe")):
                return QuestionSolver._run_cli([*base_args, "headless", prompt], "", env, timeout)
            return QuestionSolver._run_cli(base_args, prompt, env, timeout)
        args = _command(cfg.get("custom_cmd_template", ""), "custom_cmd_template")
        return QuestionSolver._run_cli(args, json.dumps(question, ensure_ascii=False), env, timeout)

    @staticmethod
    def _run_cli(args: list[str], prompt: str, env: dict, timeout: float) -> str:
        result = subprocess.run(
            args, input=prompt, capture_output=True, encoding="utf-8", errors="replace",
            env=env, timeout=timeout,
        )
        if result.returncode:
            raw_err = (result.stderr or result.stdout or "").strip()
            lines = [line.strip() for line in raw_err.splitlines() if line.strip()]
            hint = " | ".join(lines[-2:])[:220] if lines else ""
            suffix = f"：{hint}" if hint else ""
            raise RuntimeError(f"解题 Agent 执行失败，退出码 {result.returncode}{suffix}")
        return result.stdout
