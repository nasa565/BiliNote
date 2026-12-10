from app.db.models.video_tasks import VideoTask
from app.db.engine import SessionLocal
from app.utils.logger import get_logger

logger = get_logger(__name__)


# 插入任务
def insert_video_task(video_id: str, platform: str, task_id: str):
    db = SessionLocal()
    try:
        task = VideoTask(video_id=video_id, platform=platform, task_id=task_id)
        db.add(task)
        db.commit()
        db.refresh(task)
        logger.info(f"Video task inserted successfully. video_id: {video_id}, platform: {platform}, task_id: {task_id}")
    except Exception as e:
        logger.error(f"Failed to insert video task: {e}")
    finally:
        db.close()


# 查询任务（最新一条）
def get_task_by_video(video_id: str, platform: str):
    db = SessionLocal()
    try:
        task = (
            db.query(VideoTask)
            .filter_by(video_id=video_id, platform=platform)
            .order_by(VideoTask.created_at.desc())
            .first()
        )
        if task:
            logger.info(f"Task found for video_id: {video_id} and platform: {platform}")
            return task.task_id
        else:
            logger.info(f"No task found for video_id: {video_id} and platform: {platform}")
            return None
    except Exception as e:
        logger.error(f"Failed to get task by video: {e}")
    finally:
        db.close()


# 列出某个视频下的所有 task_id（删除流程需要把产物文件一并清掉）
def list_task_ids_by_video(video_id: str, platform: str) -> list[str]:
    db = SessionLocal()
    try:
        rows = (
            db.query(VideoTask.task_id)
            .filter_by(video_id=video_id, platform=platform)
            .order_by(VideoTask.created_at.desc())
            .all()
        )
        return [r[0] for r in rows if r and r[0]]
    except Exception as e:
        logger.error(f"Failed to list task ids by video: {e}")
        return []
    finally:
        db.close()


# 删除任务
def delete_task_by_video(video_id: str, platform: str) -> int:
    """删除该视频下的所有任务记录，返回实际删除条数。"""
    db = SessionLocal()
    try:
        tasks = (
            db.query(VideoTask)
            .filter_by(video_id=video_id, platform=platform)
            .all()
        )
        for task in tasks:
            db.delete(task)
        db.commit()
        logger.info(f"Task(s) deleted for video_id: {video_id} and platform: {platform}")
        return len(tasks)
    except Exception as e:
        logger.error(f"Failed to delete task by video: {e}")
        db.rollback()
        return 0
    finally:
        db.close()