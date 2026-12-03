from src.db.connection import PostgresCapabilities, detect_capabilities, get_connection
from src.db.repository import KnowledgeRepository
from src.db.schema import ensure_project_partitions, init_database

__all__ = [
    "PostgresCapabilities",
    "detect_capabilities",
    "get_connection",
    "init_database",
    "ensure_project_partitions",
    "KnowledgeRepository",
]
