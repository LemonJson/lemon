"""小组名出数上限配置路由"""
import math
import threading
import time
from collections import defaultdict
from datetime import date, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, insert
from sqlalchemy.orm import Session

from ..database import get_db, SessionLocal
from ..deps import get_current_user, require_admin
from ..models import GroupConfig, Order, DailyData, DailyGroupStat, Alert, Customer, SysConfig
from ..pagination import paginate, ok_page

router = APIRouter(prefix="/api/groups", tags=["groups"])

# 小组日活统计缓存：汇总表查询很轻，缓存只做短时防抖；
# 采用 stale-while-revalidate，请求永远返回旧值、后台刷新，不再持锁同步计算。
_STAT_TTL = 30.0
_stat_cache = {}  # key -> {"ts", "total_by_g", "days_by_g", "refreshing"}
_stat_cache_lock = threading.Lock()


def _invalidate_group_cache():
    """停单/复提/删除订单/新增/编辑/导入日活后，清除小组日活统计缓存"""
    with _stat_cache_lock:
        _stat_cache.clear()


def _user_label(user):
    return (user.nickname or user.username) if user else ""


def _non_bill_dates(db):
    """读取手动设定的非提单日（逗号分隔的日期列表）"""
    cfg = db.query(SysConfig).filter(SysConfig.key == "non_bill_dates").first()
    if not cfg or not cfg.value:
        return set()
    dates = set()
    for s in (cfg.value or "").replace("，", ",").split(","):
        s = s.strip()
        if not s:
            continue
        try:
            dates.add(datetime.strptime(s, "%Y-%m-%d").date())
        except ValueError:
            pass
    return dates


def _is_bill_date(d, non_bill):
    """判断是否提单日：非周五(4)、非周六(5)、不在手动设定的非提单日"""
    if d.weekday() in (4, 5):
        return False
    if d in non_bill:
        return False
    return True


def _days_to_next_bill(db):
    """从今天到下一个提单日的天数（所有小组共用，一次算好避免逐小组重复查 SysConfig）"""
    non_bill = _non_bill_dates(db)
    today = date.today()
    d = today
    while not _is_bill_date(d, non_bill):
        d += timedelta(days=1)
    return (d - today).days


def _should_warn(limit, total, avg, base_total=0, days=0):
    """预警：预测到下一个提单日前，累计日活会达到（计划出数+已出快照）- 每日出数量，则预警"""
    if limit <= 0 or avg <= 0:
        return False
    # 剩余可出数 = (计划出数 + 已出快照) - 当前累计
    return (limit + base_total - total) <= (days + 1) * avg


def _group_stat_built(db):
    """汇总表是否已完成首次全量构建"""
    cfg = db.query(SysConfig).filter(SysConfig.key == "daily_group_stat_built").first()
    return bool(cfg and str(cfg.value) == "1")


def _mark_group_stat_built(db):
    cfg = db.query(SysConfig).filter(SysConfig.key == "daily_group_stat_built").first()
    if cfg:
        cfg.value = "1"
    else:
        db.add(SysConfig(key="daily_group_stat_built", value="1"))
    db.commit()


def _active_tasks_subquery(db):
    """当前有效订单（未提/在执）的 task_id 子查询"""
    return db.query(Order.task_id).filter(
        Order.status.in_(("未提", "在执")), Order.deleted_at.is_(None),
        Order.task_id.isnot(None), Order.task_id != "").subquery()


def _rebuild_group_stat(db, dates):
    """按日期重建小组汇总表（幂等，供导入/删除/编辑/对账调用）。返回写入行数。"""
    ds = sorted({d for d in (dates or []) if d})
    if not ds:
        return 0
    total = 0
    for d in ds:
        db.query(DailyGroupStat).filter(DailyGroupStat.biz_date == d).delete(synchronize_session=False)
        rows = db.query(DailyData.task_id, DailyData.group_name, func.count(DailyData.id)) \
            .filter(DailyData.biz_date == d,
                    DailyData.task_id.isnot(None), DailyData.task_id != "",
                    DailyData.group_name.isnot(None), DailyData.group_name != "") \
            .group_by(DailyData.task_id, DailyData.group_name).all()
        if rows:
            db.execute(insert(DailyGroupStat), [
                {"biz_date": d, "task_id": t, "group_name": g, "cnt": int(c)} for t, g, c in rows])
            total += len(rows)
    return total


def _summary_totals(db, names=None, start=None):
    """汇总表口径统计（等价旧查询）：当前在执 task_id 的日活数/去重天数，按小组分组"""
    active = _active_tasks_subquery(db)
    q = db.query(DailyGroupStat.group_name, func.sum(DailyGroupStat.cnt),
                 func.count(func.distinct(DailyGroupStat.biz_date))) \
        .join(active, DailyGroupStat.task_id == active.c.task_id) \
        .filter(DailyGroupStat.group_name.isnot(None), DailyGroupStat.group_name != "")
    if names is not None:
        q = q.filter(DailyGroupStat.group_name.in_(list(names)))
    if start:
        q = q.filter(DailyGroupStat.biz_date >= start)
    rows = q.group_by(DailyGroupStat.group_name).all()
    total_by_g = {g: int(t or 0) for g, t, _ in rows}
    days_by_g = {g: int(d or 0) for g, _, d in rows}
    return total_by_g, days_by_g


def _legacy_totals(db, names=None, start=None):
    """旧口径（直接扫 daily_data），仅用于汇总表首次回填期间的兜底；按 names 收窄"""
    active = _active_tasks_subquery(db)
    q = db.query(DailyData.group_name, func.count(DailyData.id),
                 func.count(func.distinct(DailyData.biz_date))) \
        .join(active, DailyData.task_id == active.c.task_id) \
        .filter(DailyData.group_name.isnot(None), DailyData.group_name != "")
    if names is not None:
        q = q.filter(DailyData.group_name.in_(list(names)))
    if start:
        q = q.filter(DailyData.biz_date >= start)
    rows = q.group_by(DailyData.group_name).all()
    total_by_g = {g: int(t or 0) for g, t, _ in rows}
    days_by_g = {g: int(d or 0) for g, _, d in rows}
    return total_by_g, days_by_g


def _compute_group_totals(db, names=None, start=None):
    if _group_stat_built(db):
        return _summary_totals(db, names, start)
    return _legacy_totals(db, names, start)


def _summary_key(names):
    if names is None:
        return None
    return tuple(sorted({n for n in names if n}))


def _refresh_group_totals(key, names):
    """后台刷新（独立 session，不阻塞请求线程）"""
    db = SessionLocal()
    try:
        total_by_g, days_by_g = _compute_group_totals(db, names)
        with _stat_cache_lock:
            _stat_cache[key] = {"ts": time.time(), "total_by_g": total_by_g,
                                "days_by_g": days_by_g, "refreshing": False}
    except Exception:  # noqa
        with _stat_cache_lock:
            ent = _stat_cache.get(key)
            if ent:
                ent["refreshing"] = False
    finally:
        db.close()


def _group_totals_cached(db, names=None):
    """带缓存的统计；过期时返回旧值并后台刷新，无缓存时同步算一次。"""
    key = _summary_key(names)
    now = time.time()
    with _stat_cache_lock:
        ent = _stat_cache.get(key)
    if ent and now - ent["ts"] < _STAT_TTL:
        return ent["total_by_g"], ent["days_by_g"]
    if ent:
        with _stat_cache_lock:
            if not ent.get("refreshing"):
                ent["refreshing"] = True
                threading.Thread(target=_refresh_group_totals, args=(key, names), daemon=True).start()
        return ent["total_by_g"], ent["days_by_g"]
    total_by_g, days_by_g = _compute_group_totals(db, names)
    with _stat_cache_lock:
        _stat_cache[key] = {"ts": time.time(), "total_by_g": total_by_g,
                            "days_by_g": days_by_g, "refreshing": False}
    return total_by_g, days_by_g


def _active_daily_totals(db, names=None):
    """各小组名「当前有效订单（未提/在执）」的日活数与去重天数（按 names 收窄）"""
    return _group_totals_cached(db, names)


def _active_daily_range(db, group_name, start_date):
    """某小组名「当前有效订单（未提/在执）」在 start_date 之后的日活数与去重天数"""
    total_by_g, days_by_g = _compute_group_totals(db, [group_name], start_date)
    return int(total_by_g.get(group_name, 0) or 0), int(days_by_g.get(group_name, 0) or 0)


def _active_daily_total(db, group_name, start_date=None):
    """某小组名「当前有效订单（未提/在执）」的日活数（按统计开始日期过滤）"""
    total_by_g, _ = _compute_group_totals(db, [group_name], start_date)
    return int(total_by_g.get(group_name, 0) or 0)


def _parse_stat_start_date(value):
    """解析统计开始日期（YYYY-MM-DD），为空返回 None"""
    s = (value or "").strip()
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=422, detail="统计开始日期格式错误")


def _group_metrics(db, names):
    """批量计算各小组的累计日活数/日均日活量/关联订单/代理（内存聚合，避免逐行 N+1）"""
    total_by_g, days_by_g = _group_totals_cached(db, names)
    # 复制，避免污染缓存字典
    total_by_g = dict(total_by_g)
    days_by_g = dict(days_by_g)
    # 对设了统计开始日期的小组，按开始日期重新统计（覆盖）
    for cfg in db.query(GroupConfig).filter(GroupConfig.group_name.in_(names)).all():
        if cfg.stat_start_date:
            total_by_g[cfg.group_name], days_by_g[cfg.group_name] = \
                _active_daily_range(db, cfg.group_name, cfg.stat_start_date)
    orders_by_g = defaultdict(list)
    for o in db.query(Order.group_name, Order.status, Order.customer_id).filter(
            Order.group_name.isnot(None), Order.group_name != "",
            Order.status.in_(("未提", "在执")),
            Order.deleted_at.is_(None)).all():
        orders_by_g[o.group_name].append(o)
    cust_ids = {o.customer_id for orders in orders_by_g.values() for o in orders if o.customer_id}
    customers = {c.id: c for c in db.query(Customer).filter(Customer.id.in_(cust_ids)).all()} if cust_ids else {}
    result = {}
    for g in names:
        total = int(total_by_g.get(g, 0) or 0)
        days = int(days_by_g.get(g, 0) or 0)
        avg = round(total / days, 1) if days else 0
        orders = orders_by_g.get(g, [])
        status = "已停" if all(o.status == "已停" for o in orders) else "在执"
        cust = None
        for o in orders:
            if o.customer_id:
                cust = customers.get(o.customer_id)
                if cust:
                    break
        result[g] = {"total": total, "avg": avg, "order_count": len(orders), "status": status,
                     "customer_code": cust.code if cust else "", "customer_name": cust.name if cust else ""}
    return result


@router.get("")
def list_groups(db: Session = Depends(get_db), _=Depends(get_current_user),
                group_name: str = "", status: str = "", warn: str = "",
                page: int = 1, per_page: int = 10):
    q = db.query(GroupConfig).order_by(GroupConfig.id)
    if group_name:
        q = q.filter(GroupConfig.group_name.like(f"%{group_name}%"))
    all_rows = q.all()  # 小组配置数量少，全量加载后 Python 层过滤状态/预警
    metrics = _group_metrics(db, [r.group_name for r in all_rows])
    days = _days_to_next_bill(db)
    today = date.today()
    data = []
    for r in all_rows:
        m = metrics.get(r.group_name, {"total": 0, "avg": 0, "order_count": 0, "status": "在执",
                                       "customer_code": "", "customer_name": ""})
        limit = int(r.limit or 0)
        base_total = int(r.base_total or 0)
        total_limit = limit + base_total
        warn_flag = _should_warn(limit, m["total"], m["avg"], base_total, days)
        if status and m["status"] != status:
            continue
        if warn == "是" and not warn_flag:
            continue
        if warn == "否" and warn_flag:
            continue
        # 预计截止日：剩余可出数 ÷ 日均，从今天往后推自然日（无法预测则留空）
        remain = total_limit - m["total"]
        est_end_date = ""
        if m["avg"] and m["avg"] > 0 and remain > 0:
            est_days = math.ceil(remain / m["avg"])
            est_end_date = (today + timedelta(days=est_days)).strftime("%Y-%m-%d")
        data.append({
            "id": r.id, "group_name": r.group_name, "limit": limit,
            "daily_total": m["total"], "daily_avg": m["avg"],
            "order_count": m["order_count"], "status": m["status"], "warn": bool(warn_flag),
            "customer_code": m["customer_code"], "customer_name": m["customer_name"],
            "base_total": base_total, "total_limit": total_limit,
            "stat_start_date": r.stat_start_date.strftime("%Y-%m-%d") if r.stat_start_date else "",
            "est_end_date": est_end_date,
        })
    total = len(data)
    start = (page - 1) * per_page
    return ok_page(data[start:start + per_page], total)


@router.get("/options")
def group_options(db: Session = Depends(get_db), _=Depends(get_current_user)):
    """未提/在执订单的「小组名 + 一级代理」关联列表（新增配置下拉联动用）"""
    rows = db.query(Order.group_name, Order.customer_id).filter(
        Order.status.in_(("未提", "在执")), Order.deleted_at.is_(None),
        Order.group_name.isnot(None), Order.group_name != "").distinct().all()
    cids = {r[1] for r in rows if r[1]}
    customers = {c.id: c for c in db.query(Customer).filter(Customer.id.in_(cids)).all()} if cids else {}
    total_by_g, _ = _active_daily_totals(db, [r[0] for r in rows])
    data = []
    for g, cid in rows:
        c = customers.get(cid)
        data.append({
            "group_name": g,
            "customer_id": cid,
            "customer_code": c.code if c else "",
            "customer_name": c.name if c else "",
            "daily_total": int(total_by_g.get(g, 0) or 0),
        })
    data.sort(key=lambda x: (x["customer_code"] or "", x["group_name"]))
    return {"code": 0, "data": data, "msg": "ok"}


# ============ 汇总表全量重建（管理员对账用） ============
_REBUILD_STATE = {"status": "idle", "done": 0, "total": 0, "rows": 0,
                  "started_at": None, "finished_at": None, "error": ""}


def _run_full_rebuild():
    db = SessionLocal()
    try:
        dates = [r[0] for r in db.query(DailyData.biz_date).distinct().order_by(DailyData.biz_date).all()]
        _REBUILD_STATE.update(status="running", done=0, total=len(dates), rows=0,
                              started_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                              finished_at=None, error="")
        for d in dates:
            _REBUILD_STATE["rows"] += _rebuild_group_stat(db, [d])
            db.commit()
            _REBUILD_STATE["done"] += 1
        _mark_group_stat_built(db)
        _REBUILD_STATE.update(status="done",
                              finished_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        _invalidate_group_cache()
    except Exception as e:  # noqa
        try:
            db.rollback()
        except Exception:  # noqa
            pass
        _REBUILD_STATE.update(status="error", error=str(e),
                              finished_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    finally:
        db.close()


@router.post("/rebuild-stat")
def rebuild_group_stat(_=Depends(require_admin)):
    """全量重建小组日活汇总表（后台执行，幂等）"""
    if _REBUILD_STATE.get("status") == "running":
        return {"code": 0, "data": dict(_REBUILD_STATE), "msg": "重建进行中，请稍候"}
    _REBUILD_STATE.update(status="running", done=0, total=0, rows=0, error="",
                          started_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"), finished_at=None)
    threading.Thread(target=_run_full_rebuild, daemon=True).start()
    return {"code": 0, "data": dict(_REBUILD_STATE), "msg": "已开始重建"}


@router.get("/rebuild-stat/status")
def rebuild_group_stat_status(_=Depends(get_current_user)):
    return {"code": 0, "data": dict(_REBUILD_STATE), "msg": "ok"}


@router.post("")
def create_group(body: dict, db: Session = Depends(get_db), _=Depends(get_current_user)):
    group_name = (body.get("group_name") or "").strip()
    if not group_name:
        raise HTTPException(status_code=422, detail="小组名不能为空")
    limit = body.get("limit")
    try:
        limit = int(limit or 0)
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail="计划出数格式错误")
    if limit < 0:
        raise HTTPException(status_code=422, detail="计划出数不能为负数")
    stat_start_date = _parse_stat_start_date(body.get("stat_start_date"))
    if db.query(GroupConfig).filter(GroupConfig.group_name == group_name).first():
        raise HTTPException(status_code=409, detail="该小组名已配置")
    base_total = _active_daily_total(db, group_name, stat_start_date)
    g = GroupConfig(group_name=group_name, limit=limit, base_total=base_total,
                    stat_start_date=stat_start_date)
    db.add(g)
    db.commit()
    return {"code": 0, "data": {"id": g.id}, "msg": "已保存"}


@router.put("/{gid}")
def update_group(gid: int, body: dict, db: Session = Depends(get_db), _=Depends(get_current_user)):
    g = db.query(GroupConfig).filter(GroupConfig.id == gid).first()
    if not g:
        raise HTTPException(status_code=404, detail="小组配置不存在")
    if "group_name" in body:
        group_name = (body.get("group_name") or "").strip()
        if not group_name:
            raise HTTPException(status_code=422, detail="小组名不能为空")
        dup = db.query(GroupConfig).filter(GroupConfig.group_name == group_name, GroupConfig.id != gid).first()
        if dup:
            raise HTTPException(status_code=409, detail="该小组名已配置")
        g.group_name = group_name
    if "limit" in body:
        try:
            limit = int(body.get("limit") or 0)
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail="计划出数格式错误")
        if limit < 0:
            raise HTTPException(status_code=422, detail="计划出数不能为负数")
        g.limit = limit
    if "stat_start_date" in body:
        g.stat_start_date = _parse_stat_start_date(body.get("stat_start_date"))
    if "group_name" in body or "limit" in body or "stat_start_date" in body:
        g.base_total = _active_daily_total(db, g.group_name, g.stat_start_date)
    db.commit()
    return {"code": 0, "data": None, "msg": "已保存"}


@router.delete("/{gid}")
def delete_group(gid: int, db: Session = Depends(get_db), _=Depends(get_current_user)):
    g = db.query(GroupConfig).filter(GroupConfig.id == gid).first()
    if not g:
        raise HTTPException(status_code=404, detail="小组配置不存在")
    db.delete(g)
    db.commit()
    return {"code": 0, "data": None, "msg": "已删除"}


@router.post("/{gid}/stop")
def stop_group(gid: int, body: dict, db: Session = Depends(get_db), user=Depends(get_current_user)):
    """停单：该小组名下所有「在执」订单批量置为「待停」（停单原因 + 更新日期）"""
    g = db.query(GroupConfig).filter(GroupConfig.id == gid).first()
    if not g:
        raise HTTPException(status_code=404, detail="小组配置不存在")
    order_date = body.get("order_date")
    od = None
    if order_date:
        try:
            od = datetime.strptime(order_date, "%Y-%m-%d").date()
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail="更新日期格式错误")
    reason = (body.get("reason") or "").strip()
    rows = db.query(Order).filter(Order.group_name == g.group_name,
                                  Order.status == "在执",
                                  Order.deleted_at.is_(None)).all()
    ids = [o.id for o in rows]
    for o in rows:
        o.stop_prev_order_date = o.order_date
        o.stop_prev_end_date = o.end_date
        if od:
            o.order_date = od
        o.end_date = o.order_date
        o.status = "待停"
        o.stop_date = date.today()
        o.stop_reason = reason
        o.updated_at = datetime.now()
        o.updated_by = _user_label(user)
    if ids:
        db.query(Alert).filter(Alert.type == "停单提醒", Alert.order_id.in_(ids),
                               Alert.status == "未处理").delete(synchronize_session=False)
    db.commit()
    return {"code": 0, "data": {"stopped": len(rows)},
            "msg": f"已提交停单 {len(rows)} 单（状态：待停）"}
