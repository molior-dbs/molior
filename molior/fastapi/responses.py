"""
Pagination of the API lists.
"""

from typing import Optional

from fastapi import Query
from sqlalchemy.orm import Query as SAQuery


# ---------------------------------------------------------------------------
# Pagination
# ---------------------------------------------------------------------------

class PaginationParams:
    """
    Reusable pagination dependency.

    Supports both page_size and per_page query parameters (matching existing API behaviour).

    Usage:

        @router.get("/things")
        def list_things(
            pagination: PaginationParams = Depends(),
            db: Session = Depends(get_db),
        ):
            query = db.query(Thing)
            total = query.count()
            results = pagination.apply(query).all()
            return {"total_result_count": total, "results": results}
    """

    def __init__(
        self,
        page: Optional[int] = Query(default=None, ge=1),
        page_size: Optional[int] = Query(default=None, alias="page_size", ge=1),
        per_page: Optional[int] = Query(default=None, alias="per_page", ge=1),
    ):
        self.page = page or 1
        self.page_size = page_size or per_page or 10

    def apply(self, query: SAQuery) -> SAQuery:
        """Apply LIMIT / OFFSET to a SQLAlchemy query."""
        return query.limit(self.page_size).offset((self.page - 1) * self.page_size)
