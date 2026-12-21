# -*- coding: utf-8 -*-
# Copyright (c) 2026, Microsynth
# For license information, please see license.txt

from __future__ import unicode_literals

import frappe
from frappe import _
from frappe.model.document import Document


class QMTrainingTemplate(Document):
	def validate(self):
		if self.validity_months and self.validity_months < 0:
			frappe.throw(_("The Validity Period must not be negative. Leave it empty for trainings that remain valid indefinitely."))
