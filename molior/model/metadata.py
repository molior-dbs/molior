from sqlalchemy import Column, String, Integer
from .database import Base


class MetaData(Base):
    __tablename__ = "metadata"

    id = Column(Integer, primary_key=True)
    name = Column(String)
    value = Column(String)


def maintenance_active(session):
    """Maintenance mode is on (metadata maintenance_mode is "true")."""
    mode = session.query(MetaData).filter_by(name="maintenance_mode").first()
    return bool(mode and mode.value == "true")
