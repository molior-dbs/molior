from sqlalchemy import Column, ForeignKey, Integer, String
from sqlalchemy.orm import relationship

from .database import Base


class BuildTask(Base):
    __tablename__ = "buildtask"

    id = Column(Integer, primary_key=True)
    build_id = Column(ForeignKey("build.id"), index=True)
    build = relationship("Build", back_populates="buildtask")
    task_id = Column(String)


def delete_buildtasks(session, build_id):
    """
    Deletes all task rows of a build: the model has one per build (Build.buildtask), older data can have more, they
    block the delete of the build (foreign key). fetch: a loaded Build.buildtask is removed from the session too.
    """
    session.query(BuildTask).filter(BuildTask.build_id == build_id).delete(synchronize_session="fetch")
