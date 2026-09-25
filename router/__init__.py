"""
Model auto-selection router.

A local OpenAI-compatible proxy between opal (or any OpenAI client)
and Ollama. It classifies each request — code, general, vision — and
forwards it to the model registered for that category, logging every
routing decision for the sovereignty/auto-selection demo.
"""
