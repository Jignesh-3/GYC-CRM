import uuid
import re
import secrets
import os
import json
import random
import smtplib
import urllib.request
import urllib.parse
import logging
from datetime import datetime, timedelta, date
from email.message import EmailMessage
from decimal import Decimal
from contextlib import asynccontextmanager
from typing import List, Dict, Any, Optional
from pydantic import BaseModel, EmailStr
import pymysql
import hmac
import hashlib
import httpx
import bcrypt
import jwt
from jwt.exceptions import PyJWTError

from google.oauth2 import id_token
from google.auth.transport import requests as google_requests
from fastapi import FastAPI, HTTPException, status, Query, Depends, Request
from fastapi.responses import FileResponse, Response
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from fastapi.middleware.cors import CORSMiddleware
from backend.security import create_access_token, decode_access_token, verify_password, get_password_hash
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware

from backend.database import init_db_pool, close_db_pool, get_db_cursor
from backend.ledger import (
    record_new_order_and_commission, 
    transition_order_status, 
    disburse_creator_payout,
    submit_ugc_deliverable,
    review_ugc_deliverable,
    execute_batch_payout
)
from backend.schemas import (
    InfluencerBlacklistRequest,
    OrderIngestRequest,
    OrderStatusUpdateRequest,
    BatchDisbursementRequest,
    LoginRequest,
    LoginResponse,
    CreatorDossierUpdate,
    BrandCreateRequest,
    GoogleLoginRequest,
    ForgotPasswordRequest,
    ResetPasswordRequest,
    CreatorOnboardingRequest,
    BrandOnboardingRequest,
    RegisterRequest,
    GenerateAffiliateLinkRequest,
    UpdateLinkStatusRequest
)

from urllib.parse import urlencode, urlparse, parse_qsl, urlunparse


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Initialize MySQL pool on startup
    await init_db_pool()
    yield
    # Cleanly drain and close pool on shutdown
    await close_db_pool()


app = FastAPI(
    title="Get You Collab CRM API",
    version="1.0.0",
    description="High-velocity Creator Commerce, Affiliate Ledger, and Talent Operations API",
    lifespan=lifespan
)
# Initialize rate limiter (100 requests/min global default per IP)
limiter = Limiter(key_func=get_remote_address, default_limits=["100/minute"])
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
app.add_middleware(SlowAPIMiddleware)


@app.exception_handler(RateLimitExceeded)
async def custom_rate_limit_handler(request: Request, exc: RateLimitExceeded):
    return JSONResponse(
        status_code=429,
        content={"detail": "Too many login attempts. Please wait 60 seconds and try again."}
    )

# Enable CORS for local static frontend
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Securtiy keys
SECRET_KEY = os.getenv("JWT_SECRET_KEY", "your-fallback-super-secure-secret-key-change-this")
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 24  # 24 hours

# --- 1. Health & Heartbeat ---
@app.get("/api/v1/health", tags=["System"])
async def health_check():
    async with get_db_cursor() as cursor:
        await cursor.execute("SELECT 1 AS heartbeat;")
        result = await cursor.fetchone()
    return {"status": "ONLINE", "database": "CONNECTED", "heartbeat": result["heartbeat"]}


# --- Brands Endpoint ---
@app.get("/api/v1/brands", tags=["Brands"])
async def list_brands():
    """Fetch all registered brand entities for attribution routing."""
    async with get_db_cursor() as cursor:
        await cursor.execute("SELECT id, name, website_url FROM brands ORDER BY name ASC;")
        rows = await cursor.fetchall()
    return rows

# --- Brands Creation Endpoint ---
@app.post("/api/v1/admin/brands", tags=["Admin Operations"])
async def create_admin_brand(payload: BrandCreateRequest):
    """Creates a new partner brand in the brands table."""
    clean_name = (payload.name or "").strip()
    if not clean_name:
        raise HTTPException(status_code=400, detail="Brand name is required.")

    clean_website = (payload.website_url or "").strip() or None
    new_brand_id = str(uuid.uuid4())

    async with get_db_cursor() as cursor:
        await cursor.execute(
            """
            INSERT INTO brands (id, name, website_url)
            VALUES (%s, %s, %s);
            """,
            (new_brand_id, clean_name, clean_website),
        )

    return {
        "id": new_brand_id,
        "name": clean_name,
        "website_url": clean_website,
    }


# --- 2. Dashboard KPI Summary ---
@app.get("/api/v1/dashboard/metrics", tags=["Dashboard"])
async def get_dashboard_metrics():
    """Returns aggregated high-level KPIs for the executive suite."""
    async with get_db_cursor() as cursor:
        # Total GMV
        await cursor.execute(
            "SELECT COALESCE(SUM(order_amount), 0) AS total_gmv FROM orders WHERE order_status != 'CANCELLED';"
        )
        gmv_row = await cursor.fetchone()

        # Payable Commissions
        await cursor.execute(
            "SELECT COALESCE(SUM(commission_amount), 0) AS total_payable FROM commission_ledger WHERE commission_status = 'PAYABLE';"
        )
        payable_row = await cursor.fetchone()

        # Influencer Counts
        await cursor.execute("SELECT COUNT(*) AS total_creators FROM influencers;")
        creators_row = await cursor.fetchone()

        await cursor.execute("SELECT COUNT(*) AS blacklisted_creators FROM influencers WHERE is_blacklisted = 1;")
        blacklisted_row = await cursor.fetchone()

    return {
        "total_gmv": float(gmv_row["total_gmv"]),
        "payable_commissions": float(payable_row["total_payable"]),
        "total_creators": creators_row["total_creators"],
        "blacklisted_creators": blacklisted_row["blacklisted_creators"]
    }


# --- 3. Influencer Management & Roster ---
@app.get("/api/v1/influencers", tags=["Influencers"])
async def list_influencers(
    filter_status: str = Query(default="ALL", description="Filter: ALL, ACTIVE, BLACKLISTED")
):
    """Fetches talent roster along with their attributed sales and commission balances."""
    query = """
        SELECT 
            i.id,
            i.name,
            i.email,
            i.phone_number,
            i.registration_fee_status,
            i.is_blacklisted,
            i.blacklist_reason,
            COALESCE(SUM(o.order_amount), 0.00) AS total_sales_attributed,
            COALESCE(
                SUM(CASE WHEN cl.commission_status = 'PAYABLE' THEN cl.commission_amount ELSE 0 END), 
                0.00
            ) AS payable_commission
        FROM influencers i
        LEFT JOIN orders o ON i.id = o.influencer_id AND o.order_status != 'CANCELLED'
        LEFT JOIN commission_ledger cl ON o.id = cl.order_id
    """
    params = []
    if filter_status == "BLACKLISTED":
        query += " WHERE i.is_blacklisted = 1"
    elif filter_status == "ACTIVE":
        query += " WHERE i.is_blacklisted = 0"

    query += " GROUP BY i.id ORDER BY total_sales_attributed DESC;"

    async with get_db_cursor() as cursor:
        await cursor.execute(query, tuple(params))
        rows = await cursor.fetchall()

    return [
        {
            **dict(row),
            "total_sales_attributed": float(row["total_sales_attributed"]),
            "payable_commission": float(row["payable_commission"])
        }
        for row in rows
    ]


@app.post("/api/v1/influencers/{influencer_id}/blacklist", tags=["Influencers"])
async def blacklist_influencer(
    influencer_id: str,
    payload: InfluencerBlacklistRequest,
    actor_id: str = Query(default="admin_sys_01", description="Super Admin ID performing action")
):
    """Restricts an influencer, updates blacklist registry, and writes to audit logs."""
    async with get_db_cursor() as cursor:
        await cursor.execute("SELECT id, name, is_blacklisted FROM influencers WHERE id = %s", (influencer_id,))
        influencer = await cursor.fetchone()
        if not influencer:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Influencer not found.")

        # Update influencer record
        await cursor.execute(
            """
            UPDATE influencers 
            SET is_blacklisted = 1, blacklist_reason = %s, blacklisted_by = %s 
            WHERE id = %s
            """,
            (payload.reason, actor_id, influencer_id)
        )

        # Log action to audit trail
        audit_id = str(uuid.uuid4())
        await cursor.execute(
            """
            INSERT INTO audit_logs (id, actor_id, actor_role, action_type, target_entity, target_id, metadata_json)
            VALUES (%s, %s, 'SUPER_ADMIN', 'BLACKLIST_INFLUENCER', 'influencers', %s, %s)
            """,
            (audit_id, actor_id, influencer_id, f'{{"reason": "{payload.reason}"}}')
        )

    return {
        "status": "SUCCESS",
        "influencer_id": influencer_id,
        "is_blacklisted": True,
        "reason": payload.reason
    }


# --- 4. Order Ingestion & Commission Lifecycles ---
# @app.post("/api/v1/orders/ingest", status_code=status.HTTP_201_CREATED, tags=["Orders"])
# async def ingest_incoming_order(order_data: OrderIngestRequest):
#     """Direct webhook endpoint to record orders and generate initial pending commissions."""
#     try:
#         result = await record_new_order_and_commission(
#             order_reference=order_data.order_reference,
#             brand_id=order_data.brand_id,
#             influencer_id=order_data.influencer_id,
#             order_amount=order_data.order_amount,
#             commission_percentage=order_data.commission_percentage,
#             ugc_video_id=order_data.ugc_video_id,
#             customer_phone=order_data.customer_phone
#         )
#         return result
#     except Exception as exc:
#         raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@app.patch("/api/v1/orders/{order_id}/status", tags=["Orders"])
async def update_order_status(
    order_id: str,
    payload: OrderStatusUpdateRequest,
    actor_id: str = Query(default="admin_sys_01"),
    actor_role: str = Query(default="SUPER_ADMIN")
):
    """Updates order status and re-evaluates the commission ledger state."""
    try:
        result = await transition_order_status(
            order_id=order_id,
            new_order_status=payload.new_order_status.value,
            actor_id=actor_id,
            actor_role=actor_role,
            reason=payload.reason
        )
        return result
    except LookupError as err:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(err))
    except Exception as err:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(err))


@app.get("/api/v1/orders/recent", tags=["Admin Operations"])
async def get_recent_agency_orders():
    """Returns the latest 15 orders across all creators for agency oversight and fulfillment."""
    async with get_db_cursor() as cursor:
        await cursor.execute(
            """
            SELECT 
                o.id AS order_id,
                o.order_reference,
                b.name AS brand_name,
                i.name AS influencer_name,
                o.order_amount,
                cl.commission_amount,
                cl.commission_status,
                o.order_status,
                o.placed_at
            FROM orders o
            JOIN brands b ON o.brand_id = b.id
            JOIN influencers i ON o.influencer_id = i.id
            JOIN commission_ledger cl ON o.id = cl.order_id
            ORDER BY o.placed_at DESC
            LIMIT 15;
            """
        )
        orders = await cursor.fetchall()
        return [
            {
                **dict(row),
                "order_amount": float(row["order_amount"]),
                "commission_amount": float(row["commission_amount"]),
                "placed_at": str(row["placed_at"])
            }
            for row in orders
        ]

@app.get("/api/v1/admin/creators/{influencer_id}/brand-breakdown", tags=["Admin Operations"])
async def get_creator_brand_breakdown(influencer_id: str):
    """Returns brand-by-brand orders, attributed GMV, and commission totals for a specific creator."""
    async with get_db_cursor() as cursor:
        await cursor.execute(
            """
            SELECT 
                b.id AS brand_id,
                b.name AS brand_name,
                COUNT(DISTINCT o.id) AS total_orders,
                COALESCE(SUM(o.order_amount), 0) AS attributed_gmv,
                COALESCE(SUM(cl.commission_amount), 0) AS total_commission,
                COALESCE(SUM(CASE WHEN cl.commission_status = 'PAYABLE' THEN cl.commission_amount ELSE 0 END), 0) AS payable_commission
            FROM orders o
            JOIN brands b ON o.brand_id = b.id
            LEFT JOIN commission_ledger cl ON o.id = cl.order_id
            WHERE o.influencer_id = %s
            GROUP BY b.id, b.name
            ORDER BY attributed_gmv DESC;
            """,
            (influencer_id,)
        )
        rows = await cursor.fetchall()
        return [
            {
                "brand_id": row["brand_id"],
                "brand_name": row["brand_name"],
                "total_orders": int(row["total_orders"] or 0),
                "attributed_gmv": float(row["attributed_gmv"] or 0),
                "total_commission": float(row["total_commission"] or 0),
                "payable_commission": float(row["payable_commission"] or 0),
            }
            for row in rows
        ]

@app.get("/api/v1/admin/brands/summary", tags=["Admin Operations"])
async def get_admin_brands_summary():
    """Returns all brands with active creator count, total orders, attributed GMV, and commission totals for Super Admin."""
    async with get_db_cursor() as cursor:
        await cursor.execute(
            """
            SELECT 
                b.id AS brand_id,
                b.name AS brand_name,
                (
                    SELECT COUNT(DISTINCT creator_id)
                    FROM (
                        SELECT o2.influencer_id AS creator_id
                        FROM orders o2
                        WHERE o2.brand_id = b.id
                        UNION
                        SELECT uv.influencer_id AS creator_id
                        FROM ugc_videos uv
                        JOIN brand_deals bd ON uv.brand_deal_id = bd.id
                        WHERE bd.brand_id = b.id AND uv.review_status = 'APPROVED'
                    ) AS brand_creators
                ) AS active_creators,
                COUNT(DISTINCT o.id) AS total_orders,
                COALESCE(SUM(o.order_amount), 0) AS attributed_gmv,
                COALESCE(SUM(cl.commission_amount), 0) AS total_commission
            FROM brands b
            LEFT JOIN orders o ON b.id = o.brand_id
            LEFT JOIN commission_ledger cl ON o.id = cl.order_id
            GROUP BY b.id, b.name
            ORDER BY active_creators DESC, attributed_gmv DESC, b.name ASC;
            """
        )
        rows = await cursor.fetchall()
        return [
            {
                "brand_id": row["brand_id"],
                "brand_name": row["brand_name"],
                "active_creators": int(row["active_creators"] or 0),
                "total_orders": int(row["total_orders"] or 0),
                "attributed_gmv": float(row["attributed_gmv"] or 0),
                "total_commission": float(row["total_commission"] or 0),
            }
            for row in rows
        ]
    
@app.get("/api/v1/admin/brands/{brand_id}/creators", tags=["Admin Operations"])
async def get_brand_creators_breakdown(brand_id: str):
    """Returns all creators who have attributed orders OR approved UGC deliverables for a specific brand."""
    async with get_db_cursor() as cursor:
        await cursor.execute(
            """
            SELECT 
                i.id AS influencer_id,
                i.name AS creator_name,
                i.email AS creator_email,
                COUNT(DISTINCT o.id) AS total_orders,
                COALESCE(SUM(o.order_amount), 0) AS attributed_gmv,
                COALESCE(SUM(cl.commission_amount), 0) AS payable_commission,
                COUNT(DISTINCT uv.id) AS approved_deliverables
            FROM influencers i
            LEFT JOIN orders o 
                ON i.id = o.influencer_id AND o.brand_id = %s
            LEFT JOIN commission_ledger cl 
                ON o.id = cl.order_id
            LEFT JOIN ugc_videos uv 
                ON i.id = uv.influencer_id AND uv.review_status = 'APPROVED'
            LEFT JOIN brand_deals bd 
                ON uv.brand_deal_id = bd.id AND bd.brand_id = %s
            WHERE o.id IS NOT NULL OR bd.id IS NOT NULL
            GROUP BY i.id, i.name, i.email
            ORDER BY attributed_gmv DESC, approved_deliverables DESC, i.name ASC;
            """,
            (brand_id, brand_id),
        )
        rows = await cursor.fetchall()
        return [
            {
                "influencer_id": row["influencer_id"],
                "creator_name": row["creator_name"],
                "creator_email": row["creator_email"],
                "total_orders": int(row["total_orders"] or 0),
                "attributed_gmv": float(row["attributed_gmv"] or 0),
                "payable_commission": float(row["payable_commission"] or 0),
                "approved_deliverables": int(row["approved_deliverables"] or 0),
            }
            for row in rows
        ]
    
# --- 5. Creator Portal Endpoints ---
@app.patch("/api/v1/creators/{influencer_id}/dossier", tags=["Creator Portal"])
async def update_creator_dossier(influencer_id: str, payload: CreatorDossierUpdate):
    """Updates a creator's email and phone number across both influencers and users tables."""
    new_email = payload.email.strip().lower()
    new_phone = payload.phone_number.strip()

    if not new_email or "@" not in new_email or "." not in new_email.split("@")[-1]:
        raise HTTPException(status_code=400, detail="Please enter a valid email address.")
    if not new_phone.isdigit() or len(new_phone) != 10:
        raise HTTPException(status_code=400, detail="Phone number must be exactly 10 digits.")

    async with get_db_cursor() as cursor:
        # 1. Verify creator exists
        await cursor.execute(
            "SELECT id, name, email, phone_number FROM influencers WHERE id = %s",
            (influencer_id,)
        )
        creator = await cursor.fetchone()
        if not creator:
            raise HTTPException(status_code=404, detail="Creator not found.")

        # 2. Prevent duplicate email conflicts across influencers and users
        await cursor.execute(
            "SELECT id FROM influencers WHERE email = %s AND id != %s",
            (new_email, influencer_id)
        )
        if await cursor.fetchone():
            raise HTTPException(status_code=409, detail="This email is already registered to another creator.")

        await cursor.execute(
            "SELECT id FROM users WHERE email = %s AND (influencer_id IS NULL OR influencer_id != %s)",
            (new_email, influencer_id)
        )
        if await cursor.fetchone():
            raise HTTPException(status_code=409, detail="This email is already in use by another account.")

        # 3. Update both tables atomically so login email and dossier email stay in sync
        await cursor.execute(
            "UPDATE influencers SET email = %s, phone_number = %s WHERE id = %s",
            (new_email, new_phone, influencer_id)
        )
        await cursor.execute(
            "UPDATE users SET email = %s WHERE influencer_id = %s",
            (new_email, influencer_id)
        )

        # 4. Return updated creator record
        await cursor.execute(
            "SELECT id, name, email, phone_number, registration_fee_status, is_blacklisted FROM influencers WHERE id = %s",
            (influencer_id,)
        )
        updated_creator = await cursor.fetchone()

    return {
        "message": "Dossier updated successfully.",
        "creator": dict(updated_creator)
    }

@app.get("/api/v1/creators/{influencer_id}/dashboard", tags=["Creator Portal"])
async def get_creator_dashboard(influencer_id: str):
    """Returns private earnings, attributed sales, and active campaigns for a specific creator."""
    async with get_db_cursor() as cursor:
        # 1. Verify creator exists
        await cursor.execute(
            "SELECT id, name, email, phone_number, registration_fee_status, is_blacklisted FROM influencers WHERE id = %s",
            (influencer_id,)
        )
        creator = await cursor.fetchone()
        if not creator:
            raise HTTPException(status_code=404, detail="Creator not found.")

        # 2. Financial balances (Total GMV, Payable, Pending, Paid strictly for this creator)
        await cursor.execute(
            """
            SELECT 
                COALESCE(SUM(o.order_amount), 0.00) AS total_sales,
                COALESCE(SUM(CASE WHEN cl.commission_status = 'PAYABLE' THEN cl.commission_amount ELSE 0 END), 0.00) AS payable_commission,
                COALESCE(SUM(CASE WHEN cl.commission_status = 'PENDING' THEN cl.commission_amount ELSE 0 END), 0.00) AS pending_commission,
                COALESCE(SUM(CASE WHEN cl.commission_status = 'PAID' THEN cl.commission_amount ELSE 0 END), 0.00) AS paid_commission
            FROM orders o
            LEFT JOIN commission_ledger cl ON o.id = cl.order_id
            WHERE o.influencer_id = %s AND o.order_status != 'CANCELLED';
            """,
            (influencer_id,)
        )
        earnings = await cursor.fetchone()

        # 3. All active partner brands & campaigns available for creators to pitch/participate in
        await cursor.execute(
            """
            SELECT
                bd.id AS id,
                bd.id AS campaign_id,
                b.id AS brand_id, 
                b.name AS brand_name, 
                b.website_url, 
                bd.title AS campaign_title,
                COALESCE(bd.participation_fee, 0.00) AS participation_fee,
                bd.commission_percentage,
                COALESCE(bd.status, 'ACTIVE') AS status
            FROM brands b
            JOIN brand_deals bd ON b.id = bd.brand_id
            WHERE COALESCE(bd.status, 'ACTIVE') = 'ACTIVE'
            ORDER BY b.name ASC, bd.title ASC;
            """
        )
        campaigns = await cursor.fetchall()

        # 4. Recent attributed orders with clearance dates & brand cooling-off window
        # 4. Recent attributed orders with clearance calculations
        await cursor.execute(
            """
            SELECT 
                o.id AS order_id,
                o.order_reference,
                b.name AS brand_name,
                7 AS return_window_days,
                o.order_amount,
                cl.commission_amount,
                cl.commission_status,
                o.order_status,
                o.placed_at,
                cl.payout_batch_id,
                cl.payout_timestamp
            FROM orders o
            JOIN brands b ON o.brand_id = b.id
            JOIN commission_ledger cl ON o.id = cl.order_id
            WHERE o.influencer_id = %s
            ORDER BY o.placed_at DESC
            LIMIT 15;
            """,
            (influencer_id,)
        )
        recent_orders = await cursor.fetchall()

    return {
        "creator": dict(creator),
        "earnings": {
            "total_sales": float(earnings["total_sales"]),
            "payable_commission": float(earnings["payable_commission"]),
            "pending_commission": float(earnings["pending_commission"]),
            "paid_commission": float(earnings["paid_commission"])
        },
        "campaigns": [
            {
                **dict(c),
                "participation_fee": float(c["participation_fee"]),
                "commission_percentage": float(c["commission_percentage"])
            }
            for c in campaigns
        ],
        "recent_orders": [
            {
                **dict(ord),
                "order_amount": float(ord["order_amount"]),
                "commission_amount": float(ord["commission_amount"]),
                "return_window_days": int(ord.get("return_window_days") or 7),
                "placed_at": str(ord["placed_at"]) if ord.get("placed_at") else None,
                "delivered_at": str(ord.get("delivered_at")) if ord.get("delivered_at") else None,
                "payout_timestamp": str(ord.get("payout_timestamp")) if ord.get("payout_timestamp") else None,
            }
            for ord in recent_orders
        ]
    }


@app.post("/api/v1/creators/{influencer_id}/payout", tags=["Admin Operations"])
async def process_creator_payout(
    influencer_id: str,
    payload: Dict[str, Any],
    actor_id: str = Query(default="admin_sys_01"),
    actor_role: str = Query(default="SUPER_ADMIN")
):
    """
    Executes a payout disbursement for a creator, converting all PAYABLE commissions to PAID.
    Expects payload: {"payout_reference": "UTR-XXXXX" or "PAYOUT-XXXXX"}
    """
    payout_ref = payload.get("payout_reference")
    if not payout_ref or not str(payout_ref).strip():
        # Auto-generate a clean timestamped reference if none provided
        payout_ref = f"PAYOUT-{uuid.uuid4().hex[:8].upper()}"

    try:
        result = await disburse_creator_payout(
            influencer_id=influencer_id,
            payout_reference=payout_ref,
            actor_id=actor_id,
            actor_role=actor_role
        )
        return result
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

# ============================================================================
# 5b. UGC Deliverables & Campaign Review Endpoints
# ============================================================================

@app.get("/api/v1/ugc/stream", tags=["UGC Review"])
async def get_ugc_submissions(influencer_id: Optional[str] = None):
    """
    Retrieves UGC deliverable submissions.
    Strictly isolated: If influencer_id is provided, returns ONLY that creator's submissions.
    """
    async with get_db_cursor() as cursor:
        if influencer_id:
            await cursor.execute(
                """
                SELECT u.id, u.brand_deal_id, u.influencer_id, u.video_url, u.caption_copy,
                       u.review_status, u.admin_feedback, u.submitted_at, u.reviewed_at,
                       b.title AS campaign_title, COALESCE(b.participation_fee, 0.00) AS participation_fee, 
                       br.name AS brand_name, i.name AS influencer_name
                FROM ugc_videos u
                JOIN brand_deals b ON u.brand_deal_id = b.id
                JOIN brands br ON b.brand_id = br.id
                JOIN influencers i ON u.influencer_id = i.id
                WHERE u.influencer_id = %s
                ORDER BY u.submitted_at DESC;
                """,
                (influencer_id,)
            )
        else:
            # Admin only stream
            await cursor.execute(
                """
                SELECT u.id, u.brand_deal_id, u.influencer_id, u.video_url, u.caption_copy,
                       u.review_status, u.admin_feedback, u.submitted_at, u.reviewed_at,
                       b.title AS campaign_title, COALESCE(b.participation_fee, 0.00) AS participation_fee, 
                       br.name AS brand_name, i.name AS influencer_name
                FROM ugc_videos u
                JOIN brand_deals b ON u.brand_deal_id = b.id
                JOIN brands br ON b.brand_id = br.id
                JOIN influencers i ON u.influencer_id = i.id
                ORDER BY u.submitted_at DESC;
                """
            )
        rows = await cursor.fetchall()

    return [
        {
            **dict(r),
            "participation_fee": float(r["participation_fee"]),
            "submitted_at": str(r["submitted_at"]) if r["submitted_at"] else None,
            "reviewed_at": str(r["reviewed_at"]) if r["reviewed_at"] else None
        }
        for r in rows
    ]

# Payment Checking for the creator to submit the pitch for the campaign
@app.post("/api/v1/ugc/create-payment-order", tags=["UGC Review"])
async def create_ugc_payment_order(payload: Dict[str, Any]):
    """
    Creates a Razorpay Test/Live order using the exact `participation_fee`
    configured by the Super Admin on `brand_deals`.
    """
    influencer_id = (payload.get("influencer_id") or "").strip()
    brand_deal_id = (payload.get("brand_deal_id") or "").strip()

    if not influencer_id or not brand_deal_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="influencer_id and brand_deal_id are required."
        )

    async with get_db_cursor() as cursor:
        await cursor.execute(
            "SELECT id, title, participation_fee FROM brand_deals WHERE id = %s LIMIT 1",
            (brand_deal_id,)
        )
        raw_deal = await cursor.fetchone()
        deal = _row_to_dict(raw_deal, ["id", "title", "participation_fee"])
        if not deal:
            raise HTTPException(status_code=404, detail="Campaign / brand deal not found.")

        fee = float(deal.get("participation_fee") or 0)
        if fee <= 0:
            return {"free_submission": True, "amount": 0}

        # Reuse existing PAID order if creator already paid for this deal (prevents double-charging)
        await cursor.execute(
            """
            SELECT razorpay_order_id, razorpay_payment_id, razorpay_signature
            FROM deal_application_payments
            WHERE brand_deal_id = %s AND influencer_id = %s AND status = 'PAID'
            LIMIT 1
            """,
            (brand_deal_id, influencer_id)
        )
        existing_paid = _row_to_dict(
            await cursor.fetchone(),
            ["razorpay_order_id", "razorpay_payment_id", "razorpay_signature"]
        )
        if existing_paid:
            return {
                "already_paid": True,
                "amount": fee,
                **existing_paid
            }

        rzp_key_id = os.getenv("RAZORPAY_KEY_ID", "").strip()
        rzp_key_secret = os.getenv("RAZORPAY_KEY_SECRET", "").strip()
        if not rzp_key_id or not rzp_key_secret:
            raise HTTPException(
                status_code=500,
                detail="Razorpay test keys are not configured on the server."
            )

        amount_paise = int(round(fee * 100))
        receipt_id = f"ugc_{uuid.uuid4().hex[:24]}"

        async with httpx.AsyncClient(timeout=15.0) as client:
            rzp_resp = await client.post(
                "https://api.razorpay.com/v1/orders",
                auth=(rzp_key_id, rzp_key_secret),
                json={
                    "amount": amount_paise,
                    "currency": "INR",
                    "receipt": receipt_id,
                    "notes": {
                        "brand_deal_id": brand_deal_id,
                        "influencer_id": influencer_id
                    }
                }
            )

        if rzp_resp.status_code >= 400:
            raise HTTPException(
                status_code=502,
                detail=f"Razorpay order creation failed: {rzp_resp.text}"
            )

        rzp_order = rzp_resp.json()
        order_id = rzp_order["id"]
        payment_row_id = str(uuid.uuid4())

        await cursor.execute(
            """
            INSERT INTO deal_application_payments
                (id, brand_deal_id, influencer_id, razorpay_order_id, amount, currency, status)
            VALUES (%s, %s, %s, %s, %s, 'INR', 'PENDING')
            """,
            (payment_row_id, brand_deal_id, influencer_id, order_id, fee)
        )
        conn = getattr(cursor, "connection", None)
        if conn and hasattr(conn, "commit"):
            commit_res = conn.commit()
            if hasattr(commit_res, "__await__"):
                await commit_res

    return {
        "free_submission": False,
        "key_id": rzp_key_id,
        "order_id": order_id,
        "amount": amount_paise,
        "display_amount": fee,
        "currency": "INR",
        "deal_title": deal.get("title") or "Campaign Participation Fee"
    }


@app.post("/api/v1/ugc/submit", tags=["UGC Review"])
async def submit_ugc(payload: Dict[str, Any]):
    """
    Submits a UGC video draft/link for a campaign.
    Enforces Razorpay participation fee verification if `participation_fee > 0`.
    """
    influencer_id = payload.get("influencer_id")
    brand_deal_id = payload.get("brand_deal_id")
    video_url = payload.get("video_url")
    caption_copy = payload.get("caption_copy")

    if not influencer_id or not brand_deal_id or not video_url:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing required fields: influencer_id, brand_deal_id, and video_url are required."
        )

    async with get_db_cursor() as cursor:
        await cursor.execute(
            "SELECT id, participation_fee FROM brand_deals WHERE id = %s LIMIT 1;",
            (brand_deal_id,)
        )
        deal = _row_to_dict(await cursor.fetchone(), ["id", "participation_fee"])
        if not deal:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Unauthorized: You can only submit deliverables for campaigns assigned to you."
            )

        required_fee = float(deal.get("participation_fee") or 0)
        if required_fee > 0:
            rzp_order_id = (payload.get("razorpay_order_id") or "").strip()
            rzp_payment_id = (payload.get("razorpay_payment_id") or "").strip()
            rzp_signature = (payload.get("razorpay_signature") or "").strip()

            if not rzp_order_id or not rzp_payment_id or not rzp_signature:
                raise HTTPException(
                    status_code=status.HTTP_402_PAYMENT_REQUIRED,
                    detail=f"Participation fee of ₹{required_fee:.2f} must be paid before submitting your pitch."
                )

            rzp_key_secret = os.getenv("RAZORPAY_KEY_SECRET", "").strip()
            expected_sig = hmac.new(
                rzp_key_secret.encode("utf-8"),
                f"{rzp_order_id}|{rzp_payment_id}".encode("utf-8"),
                hashlib.sha256
            ).hexdigest()

            if not hmac.compare_digest(expected_sig, rzp_signature):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Invalid Razorpay payment signature."
                )

            await cursor.execute(
                """
                UPDATE deal_application_payments
                SET status = 'PAID',
                    razorpay_payment_id = %s,
                    razorpay_signature = %s,
                    paid_at = CURRENT_TIMESTAMP
                WHERE razorpay_order_id = %s
                  AND brand_deal_id = %s
                  AND influencer_id = %s
                """,
                (rzp_payment_id, rzp_signature, rzp_order_id, brand_deal_id, influencer_id)
            )
            conn = getattr(cursor, "connection", None)
            if conn and hasattr(conn, "commit"):
                commit_res = conn.commit()
                if hasattr(commit_res, "__await__"):
                    await commit_res

    try:
        result = await submit_ugc_deliverable(
            influencer_id=influencer_id,
            brand_deal_id=brand_deal_id,
            video_url=video_url.strip(),
            caption_copy=caption_copy.strip() if caption_copy else None
        )
        return result
    except LookupError as le:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(le))
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

@app.patch("/api/v1/ugc/{ugc_id}/review", tags=["UGC Review"])
async def review_ugc(
    ugc_id: str,
    payload: Dict[str, Any],
    actor_id: str = Query(default="admin_sys_01"),
    actor_role: str = Query(default="SUPER_ADMIN")
):
    """
    Admin review of a UGC deliverable:
    Expected JSON:
    {
        "review_status": "APPROVED" | "REVISION_REQUESTED" | "REJECTED",
        "admin_feedback": "Looks great!" (optional)
    }
    """
    review_status = payload.get("review_status")
    admin_feedback = payload.get("admin_feedback")

    if not review_status:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Field 'review_status' is required."
        )

    try:
        result = await review_ugc_deliverable(
            ugc_id=ugc_id,
            review_status=review_status,
            admin_feedback=admin_feedback,
            actor_id=actor_id,
            actor_role=actor_role
        )
        return result
    except LookupError as le:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(le))
    except ValueError as ve:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(ve))
    except Exception as exc:
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc))


# --- 6. Admin Campaign Creation Endpoint ---
@app.post("/api/v1/campaigns", tags=["Admin Operations"])
async def create_campaign(payload: Dict[str, Any]):
    """Admin endpoint to launch a new campaign/brand deal."""
    deal_id = str(uuid.uuid4())
    async with get_db_cursor() as cursor:
        await cursor.execute(
            """
            INSERT INTO brand_deals (
                id, brand_id, title, description, participation_fee, commission_percentage, deal_status
            ) VALUES (%s, %s, %s, %s, %s, %s, 'ACTIVE')
            """,
            (
                deal_id,
                payload["brand_id"],
                payload["title"],
                payload.get("description", ""),
                Decimal(str(payload.get("participation_fee", "0.00"))),
                Decimal(str(payload["commission_percentage"]))
            )
        )
    return {"status": "SUCCESS", "deal_id": deal_id, "title": payload["title"]}

# --- 7. Creators Analytics Endpoint ---
@app.get("/api/v1/creators/{influencer_id}/analytics", tags=["Creator Portal"])
async def get_creator_analytics(influencer_id: str):
    """
    Returns aggregated lifetime performance, weekly GMV timeseries,
    top converting campaigns, and UGC review completion rates.
    """
    async with get_db_cursor() as cursor:
        # 1. Verify creator exists
        await cursor.execute(
            "SELECT id, name, email FROM influencers WHERE id = %s",
            (influencer_id,)
        )
        creator = await cursor.fetchone()
        if not creator:
            raise HTTPException(status_code=404, detail="Creator not found.")

        # 2. Overall KPI metrics
        await cursor.execute(
            """
            SELECT 
                COUNT(o.id) AS total_orders_count,
                COALESCE(SUM(o.order_amount), 0.00) AS total_attributed_gmv,
                COALESCE(AVG(o.order_amount), 0.00) AS average_order_value,
                COALESCE(SUM(CASE WHEN cl.commission_status = 'PAID' THEN cl.commission_amount ELSE 0.00 END), 0.00) AS paid_earnings,
                COALESCE(SUM(CASE WHEN cl.commission_status = 'PAYABLE' THEN cl.commission_amount ELSE 0.00 END), 0.00) AS payable_earnings,
                COALESCE(SUM(CASE WHEN cl.commission_status = 'PENDING' THEN cl.commission_amount ELSE 0.00 END), 0.00) AS pending_earnings,
                COALESCE(SUM(CASE WHEN o.order_status = 'DELIVERED' THEN 1 ELSE 0 END), 0) AS delivered_orders_count,
                COALESCE(SUM(CASE WHEN o.order_status IN ('RETURNED_REFUNDED', 'CANCELLED') THEN 1 ELSE 0 END), 0) AS refunded_orders_count
            FROM orders o
            LEFT JOIN commission_ledger cl ON o.id = cl.order_id
            WHERE o.influencer_id = %s;
            """,
            (influencer_id,)
        )
        kpis = await cursor.fetchone()

        # 3. Weekly trend aggregation (Last 8 weeks)
        await cursor.execute(
            """
            SELECT 
                DATE_FORMAT(o.placed_at, '%%x-W%%v') AS week_label,
                MIN(DATE(o.placed_at)) AS week_start_date,
                COUNT(o.id) AS order_volume,
                COALESCE(SUM(o.order_amount), 0.00) AS weekly_gmv,
                COALESCE(SUM(cl.commission_amount), 0.00) AS weekly_commission
            FROM orders o
            LEFT JOIN commission_ledger cl ON o.id = cl.order_id
            WHERE o.influencer_id = %s
              AND o.order_status != 'CANCELLED'
              AND o.placed_at >= DATE_SUB(CURDATE(), INTERVAL 8 WEEK)
            GROUP BY DATE_FORMAT(o.placed_at, '%%x-W%%v')
            ORDER BY week_start_date ASC;
            """,
            (influencer_id,)
        )
        weekly_trends = await cursor.fetchall()

        # 4. Top-converting campaigns
        await cursor.execute(
            """
            SELECT 
                b.name AS brand_name,
                COALESCE(bd.title, 'Direct Storefront Attribution') AS campaign_title,
                COALESCE(bd.commission_percentage, 0.00) AS commission_percentage,
                COUNT(o.id) AS orders_generated,
                COALESCE(SUM(o.order_amount), 0.00) AS total_sales_volume,
                COALESCE(SUM(cl.commission_amount), 0.00) AS total_commission_earned
            FROM orders o
            JOIN brands b ON o.brand_id = b.id
            LEFT JOIN brand_deals bd ON bd.brand_id = b.id
            LEFT JOIN commission_ledger cl ON o.id = cl.order_id
            WHERE o.influencer_id = %s
              AND o.order_status != 'CANCELLED'
            GROUP BY b.id, b.name, bd.id, bd.title, bd.commission_percentage
            ORDER BY total_sales_volume DESC
            LIMIT 5;
            """,
            (influencer_id,)
        )
        top_campaigns = await cursor.fetchall()

        # 5. UGC deliverable completion & approval metrics
        await cursor.execute(
            """
            SELECT 
                COUNT(u.id) AS total_submissions,
                COALESCE(SUM(CASE WHEN u.review_status = 'APPROVED' THEN 1 ELSE 0 END), 0) AS approved_count,
                COALESCE(SUM(CASE WHEN u.review_status = 'REVISION_REQUESTED' THEN 1 ELSE 0 END), 0) AS revision_count,
                COALESCE(SUM(CASE WHEN u.review_status = 'REJECTED' THEN 1 ELSE 0 END), 0) AS rejected_count,
                COALESCE(SUM(CASE WHEN u.review_status = 'SUBMITTED' THEN 1 ELSE 0 END), 0) AS pending_review_count,
                ROUND(
                    (COALESCE(SUM(CASE WHEN u.review_status = 'APPROVED' THEN 1 ELSE 0 END), 0) / NULLIF(COUNT(u.id), 0)) * 100, 
                    1
                ) AS approval_rate_percentage
            FROM ugc_videos u
            WHERE u.influencer_id = %s;
            """,
            (influencer_id,)
        )
        ugc_metrics = await cursor.fetchone()

    return {
        "creator": dict(creator),
        "kpis": {
            "total_orders_count": int(kpis["total_orders_count"]),
            "total_attributed_gmv": float(kpis["total_attributed_gmv"]),
            "average_order_value": float(kpis["average_order_value"]),
            "paid_earnings": float(kpis["paid_earnings"]),
            "payable_earnings": float(kpis["payable_earnings"]),
            "pending_earnings": float(kpis["pending_earnings"]),
            "delivered_orders_count": int(kpis["delivered_orders_count"]),
            "refunded_orders_count": int(kpis["refunded_orders_count"]),
        },
        "weekly_trends": [
            {
                "week_label": str(row["week_label"]),
                "week_start_date": str(row["week_start_date"]),
                "order_volume": int(row["order_volume"]),
                "weekly_gmv": float(row["weekly_gmv"]),
                "weekly_commission": float(row["weekly_commission"]),
            }
            for row in weekly_trends
        ],
        "top_campaigns": [
            {
                "brand_name": str(row["brand_name"]),
                "campaign_title": str(row["campaign_title"]),
                "commission_percentage": float(row["commission_percentage"]),
                "orders_generated": int(row["orders_generated"]),
                "total_sales_volume": float(row["total_sales_volume"]),
                "total_commission_earned": float(row["total_commission_earned"]),
            }
            for row in top_campaigns
        ],
        "ugc_metrics": {
            "total_submissions": int(ugc_metrics["total_submissions"]),
            "approved_count": int(ugc_metrics["approved_count"]),
            "revision_count": int(ugc_metrics["revision_count"]),
            "rejected_count": int(ugc_metrics["rejected_count"]),
            "pending_review_count": int(ugc_metrics["pending_review_count"]),
            "approval_rate_percentage": float(ugc_metrics["approval_rate_percentage"] or 0.0),
        }
    }

logger = logging.getLogger(__name__)

# @app.get("/api/v1/campaigns/{campaign_id}/analytics", tags=["Campaign Analytics"])
# @app.get("/api/v1/admin/campaigns/{campaign_id}/analytics", tags=["Campaign Analytics"])
# async def get_admin_campaign_analytics(campaign_id: str):
#     """
#     Returns aggregated analytics and creator leaderboard.
#     Accepts either a brand_deal id OR a brand id seamlessly.
#     """
#     try:
#         async with get_db_cursor() as cursor:
#             # 1. Resolve Brand ID (Check brand_deals first, fallback to brands directly)
#             await cursor.execute(
#                 """
#                 SELECT bd.id AS deal_id, bd.title, bd.brand_id, b.name AS brand_name, 
#                        bd.commission_percentage, bd.participation_fee
#                 FROM brand_deals bd
#                 JOIN brands b ON bd.brand_id = b.id
#                 WHERE bd.id = %s;
#                 """,
#                 (campaign_id,)
#             )
#             deal_row = await cursor.fetchone()

#             if deal_row:
#                 brand_id = deal_row["brand_id"]
#                 brand_name = deal_row["brand_name"]
#                 campaign_title = deal_row["title"]
#                 base_fee = float(deal_row["participation_fee"] or 0.0)
#                 comm_pct = float(deal_row["commission_percentage"] or 10.0)
#             else:
#                 # Fallback: maybe campaign_id is directly a brand_id
#                 await cursor.execute(
#                     "SELECT id, name, website_url FROM brands WHERE id = %s;",
#                     (campaign_id,)
#                 )
#                 brand_row = await cursor.fetchone()
#                 if not brand_row:
#                     raise HTTPException(status_code=404, detail="Campaign or Brand not found.")
#                 brand_id = brand_row["id"]
#                 brand_name = brand_row["name"]
#                 campaign_title = f"{brand_name} Performance Audit"
#                 base_fee = 0.0
#                 comm_pct = 10.0

#             # 2. Performance & Creator Leaderboard from orders & commission_ledger
#             await cursor.execute(
#                 """
#                 SELECT 
#                     i.id AS creator_id,
#                     i.name AS creator_name,
#                     COUNT(o.id) AS orders_count,
#                     COALESCE(SUM(o.order_amount), 0.00) AS attributed_gmv,
#                     COALESCE(SUM(cl.commission_amount), 0.00) AS earned_commission
#                 FROM orders o
#                 JOIN influencers i ON o.influencer_id = i.id
#                 LEFT JOIN commission_ledger cl ON o.id = cl.order_id
#                 WHERE o.brand_id = %s AND (o.order_status IS NULL OR o.order_status != 'CANCELLED')
#                 GROUP BY i.id, i.name
#                 ORDER BY attributed_gmv DESC, orders_count DESC;
#                 """,
#                 (brand_id,)
#             )
#             creators_raw = await cursor.fetchall()

#             leaderboard = []
#             total_orders = 0
#             total_gmv = 0.0
#             total_commissions = 0.0

#             for rank, c in enumerate(creators_raw, start=1):
#                 c_orders = int(c["orders_count"])
#                 c_gmv = float(c["attributed_gmv"])
#                 c_comm = float(c["earned_commission"])

#                 total_orders += c_orders
#                 total_gmv += c_gmv
#                 total_commissions += c_comm

#                 leaderboard.append({
#                     "rank": rank,
#                     "creator_id": c["creator_id"],
#                     "creator_name": c["creator_name"],
#                     "clicks": 0,
#                     "orders_count": c_orders,
#                     "conversion_rate": 100.0 if c_orders > 0 else 0.0,
#                     "attributed_gmv": c_gmv,
#                     "earned_commission": c_comm,
#                 })

#             return {
#                 "campaign": {
#                     "id": campaign_id,
#                     "title": campaign_title,
#                     "brand_name": brand_name,
#                     "commission_percentage": comm_pct,
#                     "participation_fee": base_fee,
#                     "total_clicks": 0,
#                     "total_orders": total_orders,
#                     "conversion_rate": 100.0 if total_orders > 0 else 0.0,
#                     "total_gmv": round(total_gmv, 2),
#                     "total_commissions": round(total_commissions, 2)
#                 },
#                 "leaderboard": leaderboard
#             }

#     except HTTPException:
#         raise
#     except Exception as e:
#         logger.error(f"Error fetching campaign analytics: {e}", exc_info=True)
#         raise HTTPException(status_code=500, detail=f"Database execution error: {str(e)}")
      
# --- Pending and Batch Endpoint ---
@app.get("/api/v1/admin/payouts/pending-queue", tags=["Executive Suite - Payouts"])
async def get_pending_payout_queue():
    """
    Returns all creators eligible for disbursement with pending payable commissions.
    """
    async with get_db_cursor() as cursor:
        await cursor.execute(
            """
            SELECT 
                i.id AS influencer_id,
                i.name AS creator_name,
                i.email AS creator_email,
                i.phone_number,
                COUNT(cl.id) AS payable_entries_count,
                COALESCE(SUM(cl.commission_amount), 0.00) AS total_payable_amount
            FROM influencers i
            JOIN commission_ledger cl ON i.id = cl.influencer_id
            WHERE cl.commission_status = 'PAYABLE'
              AND i.is_blacklisted = 0
            GROUP BY i.id, i.name, i.email, i.phone_number
            HAVING total_payable_amount > 0
            ORDER BY total_payable_amount DESC;
            """
        )
        queue = await cursor.fetchall()

    total_pool = sum(float(row["total_payable_amount"]) for row in queue)

    return {
        "total_creators_in_queue": len(queue),
        "total_disbursable_pool": total_pool,
        "queue": [
            {
                "influencer_id": row["influencer_id"],
                "creator_name": row["creator_name"],
                "creator_email": row["creator_email"],
                "phone_number": row["phone_number"],
                "payable_entries_count": int(row["payable_entries_count"]),
                "total_payable_amount": float(row["total_payable_amount"]),
            }
            for row in queue
        ]
    }

@app.post("/api/v1/admin/payouts/batch-disburse", tags=["Executive Suite - Payouts"])
async def disburse_batch_payouts(payload: BatchDisbursementRequest):
    """
    Atomically processes payouts for selected creators, marks entries PAID,
    records UTR batch details, and appends to audit logs.
    """
    if not payload.disbursements:
        raise HTTPException(status_code=400, detail="No creators supplied for payout.")

    async with get_db_cursor() as cursor:
        try:
            summary = await execute_batch_payout(
                cursor=cursor,
                admin_id=payload.admin_id or "admin-root",
                batch_reference=payload.batch_reference.strip(),
                payment_mode=payload.payment_mode,
                disbursements=[d.dict() for d in payload.disbursements],
                admin_notes=payload.admin_notes
            )
            return summary
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Payout batch settlement failed: {str(exc)}")

# --- Login Endpoints ---
from backend.security import verify_password, create_access_token

@app.post("/api/v1/auth/login", response_model=LoginResponse)
@limiter.limit("5/minute")
async def login(request: Request, response: Response, payload: LoginRequest):
    async with get_db_cursor() as cursor:
        # ... keep all your existing code below this untouched ...
        query = """
            SELECT id, email, password_hash, role, brand_id, influencer_id, is_active
            FROM users 
            WHERE email = %s
        """
        # If your cursor executes asynchronously, keep await; if it's synchronous, cursor.execute(...)
        # Check if cursor.execute in your other routes uses await (e.g., await cursor.execute(...))
        res = cursor.execute(query, (payload.email,))
        if hasattr(res, "__await__"):
            await res
            user = await cursor.fetchone()
        else:
            user = cursor.fetchone()

        if not user or not user["is_active"]:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid email or password",
                headers={"WWW-Authenticate": "Bearer"},
            )

        if not verify_password(payload.password, user["password_hash"]):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid email or password",
                headers={"WWW-Authenticate": "Bearer"},
            )
        if not user.get("password_hash"):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Password not set yet. Sign in with Google or click 'Forgot Password' to create one.",
            )

        token = create_access_token(
            user_id=user["id"],
            role=user["role"],
            brand_id=user["brand_id"],
            influencer_id=user["influencer_id"]
        )

        redirect_map = {
            "SUPER_ADMIN": "/index.html?view=admin",
            "BRAND_ADMIN": "/index.html?view=brand",
            "CREATOR": "/index.html?view=creator"
        }
        redirect_url = redirect_map.get(user["role"], "/index.html")

        login_data = LoginResponse(
            access_token=token,
            token_type="bearer",
            role=user["role"],
            user_id=user["id"],
            brand_id=user["brand_id"],
            influencer_id=user["influencer_id"],
            redirect_url=redirect_url
        )
        _set_auth_cookie(response, request, token)
        return login_data

# --- Helpers ---
COOKIE_NAME = "gyc_access_token"
COOKIE_MAX_AGE = 60 * 60 * 24 * 7  # 7 days (match your JWT expiry)


def _is_https_request(request: Request) -> bool:
    forwarded_proto = request.headers.get("x-forwarded-proto", "").lower()
    return request.url.scheme == "https" or forwarded_proto == "https"


def _set_auth_cookie(response: Response, request: Request, token: str) -> None:
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=COOKIE_MAX_AGE,
        httponly=True,
        secure=_is_https_request(request),  # False on http://127.0.0.1:8000, True on Render HTTPS
        samesite="lax",
        path="/",
    )


def _clear_auth_cookie(response: Response, request: Request) -> None:
    response.delete_cookie(
        key=COOKIE_NAME,
        httponly=True,
        secure=_is_https_request(request),
        samesite="lax",
        path="/",
    )


async def get_current_user(request: Request) -> dict:
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            token = auth_header.split(" ", 1)[1].strip()

    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
        )

    try:
        # Uses the same SECRET_KEY and ALGORITHM as your create_access_token()
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        user_id = payload.get("sub") or payload.get("user_id")
        if not user_id:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token payload")
        return {
            "user_id": user_id,
            "role": payload.get("role"),
            "brand_id": payload.get("brand_id"),
            "influencer_id": payload.get("influencer_id"),
        }
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session expired or invalid",
        )


@app.get("/api/v1/auth/me")
async def auth_me(current_user: dict = Depends(get_current_user)):
    return current_user


@app.post("/api/v1/auth/logout")
async def logout(request: Request, response: Response):
    _clear_auth_cookie(response, request)
    return {"message": "Logged out successfully"}


def _build_login_response(user: dict) -> LoginResponse:
    token = create_access_token(
        user_id=user["id"],
        role=user["role"],
        brand_id=user["brand_id"],
        influencer_id=user["influencer_id"]
    )
    redirect_map = {
        "SUPER_ADMIN": "/index.html?view=admin",
        "BRAND_ADMIN": "/index.html?view=brand",
        "CREATOR": "/index.html?view=creator"
    }
    return LoginResponse(
        access_token=token,
        token_type="bearer",
        role=user["role"],
        user_id=user["id"],
        brand_id=user["brand_id"],
        influencer_id=user["influencer_id"],
        redirect_url=redirect_map.get(user["role"], "/index.html")
    )

def _send_reset_otp_email(to_email: str, otp: str):
    smtp_host = os.getenv("SMTP_HOST", "smtp.gmail.com")
    smtp_port = int(os.getenv("SMTP_PORT", "587"))
    smtp_user = os.getenv("SMTP_USER", "").strip()
    smtp_pass = os.getenv("SMTP_PASS", "").strip()

    if not smtp_user or not smtp_pass:
        print(f"[DEV OTP] Password reset OTP for {to_email}: {otp}")
        return

    msg = EmailMessage()
    msg["Subject"] = f"{otp} is your Get You Collab verification code"
    msg["From"] = f"Get You Collab <{smtp_user}>"
    msg["To"] = to_email

    msg.set_content(
        f"Your Get You Collab verification code is: {otp}\n\n"
        "This code expires in 15 minutes. If you did not request this, please ignore this email."
    )

    msg.add_alternative(
        f"""
        <div style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; background-color: #0B1120; padding: 32px 16px; color: #FFFFFF;">
          <div style="max-width: 480px; margin: 0 auto; background-color: #111A2A; border: 1px solid #1E293B; border-radius: 16px; padding: 32px;">
            <div style="font-size: 13px; font-weight: 700; letter-spacing: 0.08em; text-transform: uppercase; color: #01B7F9; margin-bottom: 8px;">
              Get You Collab
            </div>
            <h2 style="margin: 0 0 12px; font-size: 22px; font-weight: 700; color: #FFFFFF;">
              Studio Access Verification
            </h2>
            <p style="margin: 0 0 24px; font-size: 14px; line-height: 1.6; color: #94A3B8;">
              Use the 6-digit verification code below to set or reset your workspace password. This code expires in <strong style="color: #FFFFFF;">15 minutes</strong>.
            </p>
            <div style="background-color: #0B1120; border: 1px solid #1749E8; border-radius: 12px; padding: 18px; text-align: center; margin-bottom: 24px;">
              <span style="font-size: 32px; font-weight: 800; letter-spacing: 8px; color: #01B7F9;">{otp}</span>
            </div>
            <p style="margin: 0; font-size: 12px; color: #64748B;">
              If you didn't request this code, you can safely ignore this email.
            </p>
          </div>
        </div>
        """,
        subtype="html"
    )

    with smtplib.SMTP(smtp_host, smtp_port) as server:
        server.starttls()
        server.login(smtp_user, smtp_pass)
        server.send_message(msg)

def _extract_user_row(row, keys):
    if not row:
        return None
    if isinstance(row, dict):
        return row
    return dict(zip(keys, row))

def _is_user_active(val) -> bool:
    if isinstance(val, (bytes, bytearray)):
        return val == b"\x01"
    return bool(val)

# --- 1. Sign in with Google (Paid & Active Users Only) ---
@app.post("/api/v1/auth/google")
@limiter.limit("15/minute")
async def google_login(request: Request, response: Response, payload: GoogleLoginRequest):
    client_id = os.getenv("GOOGLE_CLIENT_ID", "").strip()
    if not client_id:
        raise HTTPException(status_code=500, detail="Google OAuth is not configured on server.")

    try:
        idinfo = id_token.verify_oauth2_token(
            payload.credential, google_requests.Request(), client_id
        )
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid or expired Google token.")

    email = (idinfo.get("email") or "").strip().lower()
    full_name = (idinfo.get("name") or email.split("@")[0]).strip()
    google_sub = idinfo.get("sub")
    requested_role = (payload.role or "CREATOR").strip().upper()

    if not email:
        raise HTTPException(status_code=400, detail="Google account did not provide an email.")

    async with get_db_cursor() as cursor:
        q = cursor.execute("SELECT * FROM users WHERE LOWER(TRIM(email)) = %s", (email,))
        if hasattr(q, "__await__"):
            await q
            user = await cursor.fetchone()
        else:
            user = cursor.fetchone()

        onboarding_required = False

        if user:
            if not user.get("is_active"):
                raise HTTPException(status_code=403, detail="Account is inactive. Contact support.")
            if user["role"] != "SUPER_ADMIN" and user["role"] != requested_role:
                raise HTTPException(
                    status_code=403,
                    detail=f"This email is registered as {user['role']}. Please switch portal tabs to sign in."
                )
            if not user.get("google_sub") and google_sub:
                upd = cursor.execute("UPDATE users SET google_sub = %s WHERE id = %s", (google_sub, user["id"]))
                if hasattr(upd, "__await__"):
                    await upd

            if user["role"] == "CREATOR" and user.get("influencer_id"):
                inf_q = cursor.execute(
                    "SELECT creator_handle, primary_niche FROM influencers WHERE id = %s",
                    (user["influencer_id"],)
                )
                if hasattr(inf_q, "__await__"):
                    await inf_q
                    inf = await cursor.fetchone()
                else:
                    inf = cursor.fetchone()
                if not inf or not (inf.get("creator_handle") or "").strip() or not (inf.get("primary_niche") or "").strip():
                    onboarding_required = True
            elif user["role"] == "BRAND_ADMIN" and user.get("brand_id"):
                br_q = cursor.execute(
                    "SELECT website_url, brand_niche, estimated_campaign_budget FROM brands WHERE id = %s",
                    (user["brand_id"],)
                )
                if hasattr(br_q, "__await__"):
                    await br_q
                    br = await cursor.fetchone()
                else:
                    br = cursor.fetchone()
                if not br or not (br.get("website_url") or "").strip() or not (br.get("brand_niche") or "").strip():
                    onboarding_required = True
        else:
            new_user_id = str(uuid.uuid4())
            brand_id, influencer_id = None, None

            if requested_role == "BRAND_ADMIN":
                brand_id = str(uuid.uuid4())
                ins_b = cursor.execute("INSERT INTO brands (id, name) VALUES (%s, %s)", (brand_id, f"{full_name}'s Brand"))
                if hasattr(ins_b, "__await__"):
                    await ins_b
                assigned_role = "BRAND_ADMIN"
                onboarding_required = True
            else:
                influencer_id = str(uuid.uuid4())
                ins_i = cursor.execute(
                    "INSERT INTO influencers (id, name, email, password_hash) VALUES (%s, %s, %s, %s)",
                    (influencer_id, full_name, email, "")
                )
                if hasattr(ins_i, "__await__"):
                    await ins_i
                assigned_role = "CREATOR"
                onboarding_required = True

            ins_u = cursor.execute(
                "INSERT INTO users (id, email, password_hash, role, brand_id, influencer_id, is_active, google_sub) VALUES (%s, %s, %s, %s, %s, %s, 1, %s)",
                (new_user_id, email, "", assigned_role, brand_id, influencer_id, google_sub)
            )
            if hasattr(ins_u, "__await__"):
                await ins_u

            user = {
                "id": new_user_id, "email": email, "password_hash": "",
                "role": assigned_role, "brand_id": brand_id,
                "influencer_id": influencer_id, "is_active": 1,
                "google_sub": google_sub
            }

        login_data = _build_login_response(user)
        resp = login_data.model_dump() if hasattr(login_data, "model_dump") else dict(login_data)
        resp["onboarding_required"] = onboarding_required
        _set_auth_cookie(response, request, login_data.access_token)
        return resp

@app.post("/api/v1/creators/{influencer_id}/onboarding")
async def complete_creator_onboarding(influencer_id: str, payload: CreatorOnboardingRequest):
    phone = payload.phone_number.strip()
    handle = payload.creator_handle.strip()
    platform = payload.primary_platform.strip()
    tier = payload.follower_tier.strip()
    link = payload.profile_link.strip()
    niche = payload.primary_niche.strip()

    if not all([phone, handle, platform, tier, link, niche]):
        raise HTTPException(status_code=400, detail="All 6 fields are required to unlock your Creator account.")
    if not handle.startswith("@"):
        handle = f"@{handle}"

    async with get_db_cursor() as cursor:
        upd = cursor.execute(
            """
            UPDATE influencers
            SET phone_number = %s, creator_handle = %s, primary_platform = %s,
                follower_tier = %s, profile_link = %s, primary_niche = %s
            WHERE id = %s
            """,
            (phone, handle, platform, tier, link, niche, influencer_id)
        )
        if hasattr(upd, "__await__"):
            await upd

    return {"status": "ok", "message": "Creator profile completed."}

@app.post("/api/v1/brands/{brand_id}/onboarding")
async def complete_brand_onboarding(brand_id: str, payload: BrandOnboardingRequest):
    company = payload.company_name.strip()
    website = payload.website_url.strip()
    social = payload.social_media_link.strip()
    niche = payload.brand_niche.strip()
    objective = payload.campaign_objectives.strip()
    budget = payload.estimated_campaign_budget.strip()

    if not all([company, website, social, niche, objective, budget]):
        raise HTTPException(status_code=400, detail="All brand profile fields are required to unlock your Brand Console.")

    async with get_db_cursor() as cursor:
        upd = cursor.execute(
            """
            UPDATE brands
            SET name = %s, website_url = %s, social_media_link = %s,
                brand_niche = %s, campaign_objectives = %s, estimated_campaign_budget = %s
            WHERE id = %s
            """,
            (company, website, social, niche, objective, budget, brand_id)
        )
        if hasattr(upd, "__await__"):
            await upd

    return {"status": "ok", "message": "Brand profile completed."}


@app.post("/api/v1/auth/register", response_model=LoginResponse)
@limiter.limit("10/minute")
async def register_user(request: Request, response: Response, payload: RegisterRequest):
    email = payload.email.strip().lower()
    full_name = payload.full_name.strip()
    requested_role = (payload.role or "CREATOR").strip().upper()
    phone = (payload.phone_number or "").strip()

    if not email or "@" not in email:
        raise HTTPException(status_code=400, detail="Please enter a valid email address.")
    if len(payload.password) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters.")
    if not full_name:
        raise HTTPException(status_code=400, detail="Name is required.")

    # Enforce mandatory creator fields upfront
    if requested_role != "BRAND_ADMIN":
        creator_handle = (payload.creator_handle or "").strip()
        primary_platform = (payload.primary_platform or "").strip()
        follower_tier = (payload.follower_tier or "").strip()
        profile_link = (payload.profile_link or "").strip()
        primary_niche = (payload.primary_niche or "").strip()

        if not all([phone, creator_handle, primary_platform, follower_tier, profile_link, primary_niche]):
            raise HTTPException(
                status_code=400,
                detail="All creator profile fields (WhatsApp/phone, handle, platform, follower count, profile link, and primary niche) are required."
            )
        if not creator_handle.startswith("@"):
            creator_handle = f"@{creator_handle}"

        # Server-side Age & Parental Consent validation
        if not payload.dob:
            raise HTTPException(status_code=400, detail="Date of birth is required for creator registration.")

        today = date.today()
        age = today.year - payload.dob.year - ((today.month, today.day) < (payload.dob.month, payload.dob.day))
        if age < 13 or age > 100:
            raise HTTPException(status_code=400, detail="Creators must be at least 13 years old to register.")

        is_minor = 1 if age < 18 else 0
        parent_name = (payload.parent_name or "").strip() or None
        parent_contact = (payload.parent_contact or "").strip() or None
        parent_consent_given = 1 if (is_minor and payload.parent_consent_given) else 0
        parent_consent_at = datetime.utcnow() if parent_consent_given else None

        if is_minor:
            if not parent_name or not parent_contact:
                raise HTTPException(
                    status_code=400,
                    detail="Parent or legal guardian full name and contact are required for creators under 18."
                )
            if not parent_consent_given:
                raise HTTPException(
                    status_code=400,
                    detail="Parental/guardian consent is required for creators under 18."
                )
        
    hashed_pw = get_password_hash(payload.password)

    async with get_db_cursor() as cursor:
        check = cursor.execute(
            "SELECT id FROM users WHERE LOWER(TRIM(email)) = %s",
            (email,)
        )
        if hasattr(check, "__await__"):
            await check
            existing = await cursor.fetchone()
        else:
            existing = cursor.fetchone()

        if existing:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="An account with this email already exists. Please sign in instead."
            )

        brand_id = None
        influencer_id = None

        if requested_role == "BRAND_ADMIN":
            brand_id = str(uuid.uuid4())
            brand_title = (payload.company_name or f"{full_name}'s Brand").strip()
            website_url = (payload.website_url or "").strip()
            social_media_link = (payload.social_media_link or "").strip()
            brand_niche = (payload.brand_niche or "").strip()
            campaign_objectives = (payload.campaign_objectives or "").strip()
            estimated_campaign_budget = (payload.estimated_campaign_budget or "").strip()

            if not all([website_url, social_media_link, brand_niche, campaign_objectives, estimated_campaign_budget]):
                raise HTTPException(
                    status_code=400,
                    detail="Website link, social media link, brand niche, campaign objective, and estimated budget are all required."
                )

            ins_brand = cursor.execute(
                """
                INSERT INTO brands (
                    id, name, website_url, social_media_link,
                    brand_niche, campaign_objectives, estimated_campaign_budget
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    brand_id, brand_title, website_url, social_media_link,
                    brand_niche, campaign_objectives, estimated_campaign_budget
                )
            )
            if hasattr(ins_brand, "__await__"):
                await ins_brand
            assigned_role = "BRAND_ADMIN"
        else:
            influencer_id = str(uuid.uuid4())
            ins_inf = cursor.execute(
                """
                INSERT INTO influencers (
                    id, name, email, phone_number, password_hash,
                    creator_handle, primary_platform, follower_tier, profile_link, primary_niche,
                    dob, is_minor, parent_consent_given, parent_name, parent_contact, parent_consent_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    influencer_id, full_name, email, phone, hashed_pw,
                    creator_handle, primary_platform, follower_tier, profile_link, primary_niche,
                    payload.dob, is_minor, parent_consent_given, parent_name, parent_contact, parent_consent_at
                )
            )
            if hasattr(ins_inf, "__await__"):
                await ins_inf
            assigned_role = "CREATOR"

        new_user_id = str(uuid.uuid4())
        ins_user = cursor.execute(
            """
            INSERT INTO users (id, email, password_hash, role, brand_id, influencer_id, is_active)
            VALUES (%s, %s, %s, %s, %s, %s, 1)
            """,
            (new_user_id, email, hashed_pw, assigned_role, brand_id, influencer_id)
        )
        if hasattr(ins_user, "__await__"):
            await ins_user

        user = {
            "id": new_user_id,
            "email": email,
            "password_hash": hashed_pw,
            "role": assigned_role,
            "brand_id": brand_id,
            "influencer_id": influencer_id,
            "is_active": 1,
            "google_sub": None,
        }
        login_data = _build_login_response(user)
        _set_auth_cookie(response, request, login_data.access_token)
        return login_data
    
# --- 2. Forgot Password / First-Time Password Setup (Send 6-Digit OTP) ---
def _row_to_dict(raw_row, columns):
    if not raw_row:
        return None
    if isinstance(raw_row, dict):
        return raw_row
    return dict(zip(columns, raw_row))


def _row_to_dict(raw_row, columns):
    if not raw_row:
        return None
    if isinstance(raw_row, dict):
        return raw_row
    return dict(zip(columns, raw_row))


@app.post("/api/v1/auth/forgot-password")
@limiter.limit("5/minute")
async def forgot_password(request: Request, payload: ForgotPasswordRequest):
    email = payload.email.strip().lower()
    raw_role = (payload.role or "CREATOR").strip().upper()
    is_brand_portal = raw_role in ("BRAND", "BRAND_ADMIN")

    async with get_db_cursor() as cursor:
        # Debug: confirm which DB is active
        db_res = cursor.execute("SELECT DATABASE()")
        if hasattr(db_res, "__await__"):
            await db_res
            active_db = await cursor.fetchone()
        else:
            active_db = cursor.fetchone()

        # 1. Look up user in `users` by email first, then validate role in Python
        res = cursor.execute(
            "SELECT id, email, role, is_active, reset_otp_locked_until FROM users WHERE LOWER(TRIM(email)) = %s LIMIT 1",
            (email,)
        )
        if hasattr(res, "__await__"):
            await res
            raw_user = await cursor.fetchone()
        else:
            raw_user = cursor.fetchone()

        user = _row_to_dict(raw_user, ["id", "email", "role", "is_active", "reset_otp_locked_until"])

        if user:
            db_role = str(user.get("role") or "").strip().upper()
            if is_brand_portal and db_role not in ("BRAND", "BRAND_ADMIN"):
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="No Brand account found for this email address."
                )
            if not is_brand_portal and db_role not in ("CREATOR", "SUPER_ADMIN", "ADMIN"):
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="No Creator account found for this email address."
                )

        # 2. Fallback: Only check `influencers` for creators (brands store login emails strictly in `users`)
        if not user and not is_brand_portal:
            c_res = cursor.execute(
                "SELECT id, name, phone_number, email FROM influencers WHERE LOWER(TRIM(email)) = %s LIMIT 1",
                (email,)
            )
            if hasattr(c_res, "__await__"):
                await c_res
                raw_creator = await cursor.fetchone()
            else:
                raw_creator = cursor.fetchone()

            creator_row = _row_to_dict(raw_creator, ["id", "name", "phone_number", "email"])
            if creator_row:
                new_user_id = str(uuid.uuid4())
                ins = cursor.execute(
                    """
                    INSERT INTO users (id, email, password_hash, role, influencer_id, is_active)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    """,
                    (new_user_id, email, "", "CREATOR", creator_row["id"], 1)
                )
                if hasattr(ins, "__await__"):
                    await ins
                user = {"id": new_user_id, "email": email, "role": "CREATOR", "is_active": 1}

        if not user:
            portal_label = "Brand" if is_brand_portal else "Creator"
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No {portal_label} account found for this email address."
            )

        # Handle '1', 1, True, or None as active
        raw_active = user.get("is_active")
        if raw_active is not None and str(raw_active).strip().lower() in ("0", "false", "no"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This account is currently inactive."
            )
        # Restrciting till 10 minutes after 5 unsucesssful attempts
        locked_until = user.get("reset_otp_locked_until")
        if isinstance(locked_until, str):
            locked_until = datetime.fromisoformat(locked_until)
        if locked_until and datetime.utcnow() < locked_until:
            remaining_mins = max(1, int((locked_until - datetime.utcnow()).total_seconds() // 60) + 1)
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Too many failed OTP attempts. Please try requesting a new code in {remaining_mins} minute(s)."
            )

        otp = f"{secrets.randbelow(900000) + 100000}"
        expires_at = datetime.utcnow() + timedelta(minutes=5)

        upd = cursor.execute(
            "UPDATE users SET reset_otp = %s, reset_otp_expires_at = %s, reset_otp_attempts = 0, reset_otp_locked_until = NULL WHERE id = %s",
            (otp, expires_at, user["id"])
        )
        if hasattr(upd, "__await__"):
            await upd

        conn = getattr(cursor, "connection", None)
        if conn and hasattr(conn, "commit"):
            commit_res = conn.commit()
            if hasattr(commit_res, "__await__"):
                await commit_res

    _send_reset_otp_email(email, otp)
    return {"message": "A 6-digit verification code has been sent to your registered email."}

@app.post("/api/v1/auth/reset-password", response_model=LoginResponse)
@limiter.limit("5/minute")
async def reset_password(request: Request, response: Response, payload: ResetPasswordRequest):
    email = payload.email.strip().lower()
    if len(payload.new_password) < 6:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Password must be at least 6 characters long."
        )

    async with get_db_cursor() as cursor:
        res = cursor.execute(
            """
            SELECT id, email, role, brand_id, influencer_id, is_active, reset_otp, reset_otp_expires_at, reset_otp_attempts
            FROM users
            WHERE LOWER(TRIM(email)) = %s
            """,
            (email,)
        )
        if hasattr(res, "__await__"):
            await res
            raw_user = await cursor.fetchone()
        else:
            raw_user = cursor.fetchone()

        user = _extract_user_row(
            raw_user,
            ["id", "email", "role", "brand_id", "influencer_id", "is_active", "reset_otp", "reset_otp_expires_at", "reset_otp_attempts"]
        )

        if not user:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="No account found for this email address."
            )

        if user.get("is_active") is not None and not _is_user_active(user.get("is_active")):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This account is currently inactive."
            )

        stored_otp = str(user.get("reset_otp") or "").strip()
        attempts = int(user.get("reset_otp_attempts") or 0)

        if not stored_otp:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No active verification code found. Please request a new one."
            )

        expires_at = user.get("reset_otp_expires_at")
        if isinstance(expires_at, str):
            expires_at = datetime.fromisoformat(expires_at)
        if not expires_at or datetime.utcnow() > expires_at:
            clr = cursor.execute(
                "UPDATE users SET reset_otp = NULL, reset_otp_expires_at = NULL, reset_otp_attempts = 0 WHERE id = %s",
                (user["id"],)
            )
            if hasattr(clr, "__await__"):
                await clr
            conn = getattr(cursor, "connection", None)
            if conn and hasattr(conn, "commit"):
                commit_res = conn.commit()
                if hasattr(commit_res, "__await__"):
                    await commit_res
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Verification code has expired. Please request a new one."
            )

         # Cooldown for the 10 mins after unsuccessful login
        if not secrets.compare_digest(stored_otp, payload.otp.strip()):
            new_attempts = attempts + 1
            if new_attempts >= 5:
                locked_until = datetime.utcnow() + timedelta(minutes=10)
                lock_upd = cursor.execute(
                    """
                    UPDATE users
                    SET reset_otp = NULL, reset_otp_expires_at = NULL, reset_otp_attempts = 0, reset_otp_locked_until = %s
                    WHERE id = %s
                    """,
                    (locked_until, user["id"])
                )
                if hasattr(lock_upd, "__await__"):
                    await lock_upd
                conn = getattr(cursor, "connection", None)
                if conn and hasattr(conn, "commit"):
                    commit_res = conn.commit()
                    if hasattr(commit_res, "__await__"):
                        await commit_res
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Too many failed attempts. Your verification code has been invalidated—please wait 10 minutes before requesting a new one."
                )

            inc_upd = cursor.execute(
                "UPDATE users SET reset_otp_attempts = %s WHERE id = %s",
                (new_attempts, user["id"])
            )
            if hasattr(inc_upd, "__await__"):
                await inc_upd
            conn = getattr(cursor, "connection", None)
            if conn and hasattr(conn, "commit"):
                commit_res = conn.commit()
                if hasattr(commit_res, "__await__"):
                    await commit_res
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid 6-digit verification code. {5 - new_attempts} attempt(s) remaining."
            )

        hashed = get_password_hash(payload.new_password)
        upd = cursor.execute(
            """
            UPDATE users
            SET password_hash = %s, reset_otp = NULL, reset_otp_expires_at = NULL, reset_otp_attempts = 0, reset_otp_locked_until = NULL
            WHERE id = %s
            """,
            (hashed, user["id"])
        )
        if hasattr(upd, "__await__"):
            await upd

        # Ensure updated password_hash commits immediately to the database
        conn = getattr(cursor, "connection", None)
        if conn and hasattr(conn, "commit"):
            commit_res = conn.commit()
            if hasattr(commit_res, "__await__"):
                await commit_res

        login_data = _build_login_response(user)
        _set_auth_cookie(response, request, login_data.access_token)
        return login_data
    
# --- Brands Login and Data ---
@app.get("/api/v1/brand/portal-data", tags=["Brand Portal"])
async def get_brand_portal_data(brand_id: str):
    if not brand_id:
        raise HTTPException(status_code=400, detail="brand_id query parameter is required.")

    async with get_db_cursor() as cursor:
        # 1. Verify Brand Exists
        await cursor.execute(
            "SELECT id, name, website_url FROM brands WHERE id = %s;", 
            (brand_id,)
        )
        brand = await cursor.fetchone()
        if not brand:
            raise HTTPException(status_code=404, detail="Brand not found.")

        # 2. Scoped Campaigns
        await cursor.execute(
            """
            SELECT id, title, participation_fee, commission_percentage, status, created_at
            FROM brand_deals
            WHERE brand_id = %s
            ORDER BY created_at DESC;
            """,
            (brand_id,)
        )
        campaigns = await cursor.fetchall()

        # 3. Aggregated Brand Metrics (GMV, Orders, Payable Commissions)
        await cursor.execute(
            """
            SELECT 
                COALESCE(SUM(o.order_amount), 0.00) AS total_brand_gmv,
                COUNT(DISTINCT o.id) AS total_orders,
                COALESCE(
                    SUM(CASE WHEN cl.commission_status = 'PAYABLE' THEN cl.commission_amount ELSE 0 END), 
                    0.00
                ) AS payable_commissions
            FROM orders o
            LEFT JOIN commission_ledger cl ON o.id = cl.order_id
            WHERE o.brand_id = %s AND o.order_status != 'CANCELLED';
            """,
            (brand_id,)
        )
        metrics = await cursor.fetchone()

        # 4. Scoped Brand Orders (Explicit table aliases to prevent collision)
        await cursor.execute(
            """
            SELECT 
                o.id AS order_id,
                o.order_reference,
                o.brand_id,
                o.order_amount,
                o.order_status,
                o.placed_at,
                COALESCE(i.name, 'Affiliate Creator') AS influencer_name,
                COALESCE(cl.commission_amount, 0) AS commission_amount,
                COALESCE(cl.commission_status, 'PENDING') AS commission_status
            FROM orders o
            LEFT JOIN influencers i ON o.influencer_id = i.id
            LEFT JOIN commission_ledger cl ON o.id = cl.order_id
            WHERE o.brand_id = %s
            ORDER BY o.placed_at DESC
            LIMIT 20;
            """,
            (brand_id,)
        )
        orders = await cursor.fetchall()

        # 5. Creators tied to this specific brand via orders
        await cursor.execute(
            """
            SELECT 
                i.id,
                i.name,
                i.email,
                i.phone_number,
                i.registration_fee_status,
                i.is_blacklisted,
                COALESCE(SUM(o.order_amount), 0.00) AS total_sales_attributed,
                COALESCE(
                    SUM(CASE WHEN cl.commission_status = 'PAYABLE' THEN cl.commission_amount ELSE 0 END), 
                    0.00
                ) AS payable_commission
            FROM influencers i
            INNER JOIN orders o ON i.id = o.influencer_id AND o.order_status != 'CANCELLED'
            LEFT JOIN commission_ledger cl ON o.id = cl.order_id
            WHERE o.brand_id = %s
            GROUP BY i.id
            ORDER BY total_sales_attributed DESC;
            """,
            (brand_id,)
        )
        creators = await cursor.fetchall()

    active_count = sum(1 for c in creators if not c.get("is_blacklisted"))
    blacklisted_count = sum(1 for c in creators if c.get("is_blacklisted"))

    return {
        "brand": dict(brand),
        "campaigns": [dict(c) for c in campaigns],
        "metrics": {
            "total_gmv": float(metrics["total_brand_gmv"]),
            "total_orders": int(metrics["total_orders"]),
            "payable_commissions": float(metrics["payable_commissions"]),
            "total_creators": len(creators),
            "active_creators": active_count,
            "blacklisted_creators": blacklisted_count
        },
        "orders": [dict(o) for o in orders],
        "creators": [
            {
                **dict(cr),
                "total_sales_attributed": float(cr["total_sales_attributed"]),
                "payable_commission": float(cr["payable_commission"])
            }
            for cr in creators
        ]
    }
    

@app.get("/api/v1/public/campaigns")
async def get_public_latest_campaigns(limit: int = 6):
    safe_limit = max(1, min(limit, 12))
    async with get_db_cursor() as cursor:
        await cursor.execute(
            """
            SELECT 
                bd.id,
                bd.title AS campaign_title,
                bd.description,
                bd.participation_fee,
                bd.commission_percentage,
                bd.status,
                bd.deal_status,
                bd.created_at,
                b.name AS brand_name
            FROM brand_deals bd
            JOIN brands b ON bd.brand_id = b.id
            WHERE UPPER(COALESCE(bd.status, bd.deal_status, '')) IN ('ACTIVE', 'LIVE', 'OPEN')
            ORDER BY bd.created_at DESC
            LIMIT %s
            """,
            (safe_limit,)
        )
        campaigns = await cursor.fetchall()

    return {
        "count": len(campaigns),
        "campaigns": campaigns
    }

# Affiliate Links
def _sanitize_slug(raw: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "-", raw.strip().lower()).strip("-")
    return cleaned[:60] if cleaned else f"gyc-{secrets.token_hex(3)}"


def _build_tracked_url(
    base_url: str,
    slug: str,
    deal_id: str,
    coupon_code: Optional[str] = None,
    auto_apply_shopify: bool = True,
) -> str:
    if not base_url.startswith(("http://", "https://")):
        base_url = "https://" + base_url.lstrip("/")

    parsed = urlparse(base_url)
    query_params = dict(parse_qsl(parsed.query))
    query_params.update({
        "utm_source": "gyc",
        "utm_medium": "creator",
        "utm_campaign": deal_id[:8],
        "ref": slug,
    })

    # If a coupon code is paired and Shopify auto-apply is enabled:
    # Converts https://store.com/products/item -> https://store.com/discount/CODE?redirect=/products/item&...
    if coupon_code and auto_apply_shopify:
        target_path = parsed.path if parsed.path and parsed.path != "/" else "/"
        query_params["redirect"] = target_path
        new_path = f"/discount/{coupon_code.strip().upper()}"
        return urlunparse(parsed._replace(path=new_path, query=urlencode(query_params)))

    return urlunparse(parsed._replace(query=urlencode(query_params)))

# 1. Hydrate Dropdowns (All Brands, Brand Deals, Influencers)
@app.get("/api/v1/affiliate-links/context")
async def get_affiliate_context():
    async with get_db_cursor() as cursor:
        await cursor.execute("SELECT id, name, website_url, logo_url FROM brands ORDER BY name ASC")
        brands = await cursor.fetchall()

        await cursor.execute("""
            SELECT id, brand_id, title, commission_percentage, deal_status
            FROM brand_deals
            ORDER BY created_at DESC
        """)
        deals = await cursor.fetchall()

        await cursor.execute("""
            SELECT id, name, email, creator_handle, primary_platform, follower_tier
            FROM influencers
            WHERE is_blacklisted = 0 OR is_blacklisted IS NULL
            ORDER BY name ASC
        """)
        influencers = await cursor.fetchall()

    return {
        "brands": brands,
        "deals": deals,
        "influencers": influencers,
    }


# 2. List All Generated Affiliate Links (Joined with Brand, Deal & Creator)
@app.get("/api/v1/affiliate-links")
async def list_affiliate_links(
    request: Request,
    brand_id: Optional[str] = None,
    deal_id: Optional[str] = None,
    influencer_id: Optional[str] = None,
    status_filter: Optional[str] = Query(None, alias="status"),
):
    conditions = ["1=1"]
    params = []

    if brand_id:
        conditions.append("al.brand_id = %s")
        params.append(brand_id)
    if deal_id:
        conditions.append("al.deal_id = %s")
        params.append(deal_id)
    if influencer_id:
        conditions.append("al.influencer_id = %s")
        params.append(influencer_id)
    if status_filter:
        conditions.append("al.status = %s")
        params.append(status_filter)

    where_clause = " AND ".join(conditions)

    async with get_db_cursor() as cursor:
        await cursor.execute(
            f"""
            SELECT
                al.id,
                al.slug,
                al.brand_id,
                al.deal_id,
                al.influencer_id,
                al.destination_url,
                al.coupon_code,
                al.status,
                al.created_at,
                b.name AS brand_name,
                b.logo_url AS brand_logo,
                bd.title AS deal_title,
                bd.commission_percentage,
                inf.name AS influencer_name,
                inf.creator_handle,
                inf.primary_platform
            FROM affiliate_links al
            JOIN brands b ON al.brand_id = b.id
            JOIN brand_deals bd ON al.deal_id = bd.id
            JOIN influencers inf ON al.influencer_id = inf.id
            WHERE {where_clause}
            ORDER BY al.created_at DESC
            """,
            tuple(params),
        )
        rows = await cursor.fetchall()

    base_host = str(request.base_url).rstrip("/")
    for item in rows:
        item["short_url"] = f"{base_host}/r/{item['slug']}"

    return {"links": rows}


# 3. Generate a New Creator Tracking Link
@app.post("/api/v1/affiliate-links/generate")
async def generate_affiliate_link(payload: GenerateAffiliateLinkRequest, request: Request):
    async with get_db_cursor() as cursor:
        await cursor.execute("SELECT id, name, website_url FROM brands WHERE id = %s", (payload.brand_id,))
        brand = await cursor.fetchone()
        if not brand:
            raise HTTPException(status_code=404, detail="Selected brand not found.")

        await cursor.execute("SELECT id, brand_id, title FROM brand_deals WHERE id = %s", (payload.deal_id,))
        deal = await cursor.fetchone()
        if not deal or deal["brand_id"] != payload.brand_id:
            raise HTTPException(status_code=400, detail="Selected campaign does not belong to this brand.")

        await cursor.execute("SELECT id, name, creator_handle FROM influencers WHERE id = %s", (payload.influencer_id,))
        influencer = await cursor.fetchone()
        if not influencer:
            raise HTTPException(status_code=404, detail="Selected creator not found.")

        dest_url = (payload.destination_url or "").strip() or (brand.get("website_url") or "").strip()
        if not dest_url:
            raise HTTPException(
                status_code=400,
                detail="Destination URL is required because this brand has no default website URL saved.",
            )

        if payload.slug and payload.slug.strip():
            slug = _sanitize_slug(payload.slug)
        else:
            handle_base = (influencer.get("creator_handle") or influencer.get("name") or "creator").lstrip("@")
            slug = _sanitize_slug(f"{handle_base}-{secrets.token_hex(2)}")

        await cursor.execute("SELECT id FROM affiliate_links WHERE slug = %s", (slug,))
        if await cursor.fetchone():
            raise HTTPException(
                status_code=400,
                detail=f"The slug '/r/{slug}' is already taken. Choose a different custom slug.",
            )

        coupon = payload.coupon_code.strip().upper() if payload.coupon_code and payload.coupon_code.strip() else None
        if coupon:
            await cursor.execute(
                "SELECT id FROM affiliate_links WHERE brand_id = %s AND coupon_code = %s",
                (payload.brand_id, coupon),
            )
            if await cursor.fetchone():
                raise HTTPException(
                    status_code=400,
                    detail=f"Coupon code '{coupon}' is already assigned to another link for this brand.",
                )

        link_id = str(uuid.uuid4())
        await cursor.execute(
            """
            INSERT INTO affiliate_links
                (id, slug, brand_id, deal_id, influencer_id, destination_url, coupon_code, status)
            VALUES
                (%s, %s, %s, %s, %s, %s, %s, 'ACTIVE')
            """,
            (link_id, slug, payload.brand_id, payload.deal_id, payload.influencer_id, dest_url, coupon),
        )

    base_host = str(request.base_url).rstrip("/")
    return {
        "id": link_id,
        "slug": slug,
        "short_url": f"{base_host}/r/{slug}",
        "tracked_destination_url": _build_tracked_url(dest_url, slug, payload.deal_id),
        "coupon_code": coupon,
        "status": "ACTIVE",
    }


# 4. Toggle Link Status (ACTIVE / PAUSED)
@app.patch("/api/v1/affiliate-links/{link_id}/status")
async def update_affiliate_link_status(link_id: str, payload: UpdateLinkStatusRequest):
    async with get_db_cursor() as cursor:
        await cursor.execute(
            "UPDATE affiliate_links SET status = %s WHERE id = %s",
            (payload.status, link_id),
        )
        if  cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail="Affiliate link not found.")

    return {"id": link_id, "status": payload.status}


# 5. Public Zero-Write Redirect Engine (/r/{slug})
@app.get("/r/{slug}")
async def redirect_affiliate_link(slug: str):
    clean_slug = slug.strip().lower()
    async with get_db_cursor() as cursor:
        await cursor.execute(
            """
            SELECT
                al.destination_url,
                al.deal_id,
                al.coupon_code,
                al.status,
                b.supports_auto_discount
            FROM affiliate_links al
            JOIN brands b ON al.brand_id = b.id
            WHERE al.slug = %s
            LIMIT 1
            """,
            (clean_slug,),
        )
        row = await cursor.fetchone()

    if not row:
        raise HTTPException(status_code=404, detail="Tracking link not found.")

    if row["status"] != "ACTIVE":
        raise HTTPException(status_code=410, detail="This campaign link has been paused or expired.")

    target_url = _build_tracked_url(
        row["destination_url"],
        clean_slug,
        row["deal_id"],
        coupon_code=row.get("coupon_code"),
        auto_apply_shopify=bool(row.get("supports_auto_discount", 1)),
    )
    return RedirectResponse(url=target_url, status_code=302)


from fastapi.responses import RedirectResponse

@app.get("/")
async def root_redirect():
    return RedirectResponse(url="/login.html")

@app.get("/api/v1/auth/config")
async def get_auth_config():
    return {
        "google_client_id": os.getenv("GOOGLE_CLIENT_ID", "").strip()
    }

import os
from pathlib import Path

# Resolve the absolute path to the frontend folder
BASE_DIR = Path(__file__).resolve().parent.parent  # Points to omniplus/
FRONTEND_DIR = BASE_DIR / "frontend"

if FRONTEND_DIR.exists():
    # 1. Direct explicit routes
    @app.get("/")
    @app.get("/login.html")
    async def serve_login():
        return FileResponse(FRONTEND_DIR / "login.html")

    @app.get("/index.html")
    async def serve_index():
        return FileResponse(FRONTEND_DIR / "index.html")

    @app.get("/affiliate_links.html")
    async def serve_affiliate_links_page():
        return FileResponse(FRONTEND_DIR /"affiliate_links.html")

    # 2. Mount static folder for CSS, JS, and other assets
    app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="static")
    