"""Order persistence will be implemented in the ordering phase.

Orders must snapshot the plan's name, price, currency and duration when created.
Historical order amounts must never be derived from the current catalog price.
"""
