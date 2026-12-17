from __future__ import annotations

from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field


class CourseStartRequest(BaseModel):
    max_units: Optional[int] = None
    start_at: Optional[str] = None
    start_after: Optional[str] = None
    mute_video: Optional[bool] = None
    auto_answer_popup_quiz: Optional[bool] = None


class QuizStartRequest(BaseModel):
    auto_submit: Optional[bool] = None
    mastery_target_pct: Optional[float] = None
    max_retries_per_node: Optional[int] = None


class BankQuestionCreate(BaseModel):
    q_type: str = "single"
    stem: str
    options: List[Any] = Field(default_factory=list)
    answers: List[str] = Field(default_factory=list)
    answer_texts: List[str] = Field(default_factory=list)
    explanation: str = ""
    course_key: str = ""
    node_name: str = ""
    verified: bool = True


class StandardQuestion(BaseModel):
    q_type: str
    stem: str
    options: List[Dict[str, str]] = Field(default_factory=list)
    blank_count: int = 0
    node_name: str = ""


class SolveResult(BaseModel):
    answers: List[str] = Field(default_factory=list)
    answer_texts: List[str] = Field(default_factory=list)
    confidence: float = 0.0
    reasoning: str = ""
    source: str = ""


class KnowledgeImportTextRequest(BaseModel):
    title: str
    subject: str = "general"
    course_key: str = ""
    file_format: str = "txt"
    content: Optional[str] = None
    content_base64: str = ""


class KnowledgeImportPathRequest(BaseModel):
    file_path: str
    title: str = ""
    subject: str = "general"
    course_key: str = ""


class KnowledgeSearchRequest(BaseModel):
    stem: str
    options: List[Any] = Field(default_factory=list)
    q_type: str = "single"
    node_name: str = ""
    course_key: str = ""
    subject: Optional[str] = None
