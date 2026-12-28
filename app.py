"""Vercel WSGI entry point for the IMDb scraper."""
import bottle
import routes

app = bottle.default_app()
