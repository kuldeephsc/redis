from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel

import cache
import db


@asynccontextmanager
async def lifespan(_):
    db.init()
    yield


app = FastAPI(title="Redis as Cache", lifespan=lifespan)

class Price(BaseModel):
    price: float

@app.get("/products/{product_id}")
def read_product(product_id: int, response: Response):
    product, source = cache.get_or_load(
        f"product:{product_id}", lambda: db.get_product(product_id)
    )
    response.headers["X-Cache"] = source
    if product is None:
        raise HTTPException(404, "No such product", headers={"X-Cache": source})
    return product


@app.put("/product/{product_id}")
def update_price(product_id: int, body: Price):
    if not db.set_price(product_id, body.price):
        raise HTTPException(404, "No such product")
    return {"update": True, "cache_invalidate": cache.invalidate(f"product:{product_id}")}

@app.get("/stats")
def stats():
    return cache.stats

@app.get("/topology")
def topology():
    return cache.topology()
