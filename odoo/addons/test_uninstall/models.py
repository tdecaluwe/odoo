# Part of Odoo. See LICENSE file for full copyright and licensing details.

from odoo import fields, models


class Test_UninstallModel(models.Model):
    """
    This model uses different types of columns to make it possible to test
    the uninstall feature of Odoo.
    """
    _name = 'test_uninstall.model'
    _description = 'Testing Uninstall Model'

    name = fields.Char('Name')
    ref = fields.Many2one('res.users', string='User')
    rel = fields.Many2many('res.users', string='Users')

    _name_uniq = models.Constraint(
        'unique (name)',
        "Each name must be unique.",
    )


class Test_UninstallLine(models.Model):
    """ Data of the module that refers to other data of the module. """
    _name = 'test_uninstall.line'
    _description = 'Testing Uninstall Line'

    model_id = fields.Many2one('test_uninstall.model', required=True, index=True, ondelete='restrict')


class ResCountry(models.Model):
    _inherit = 'res.country'

    test_uninstall_state_id = fields.Many2one('res.country.state', index='btree_not_null', ondelete='restrict')
    test_uninstall_category_ids = fields.Many2many('res.partner.category', ondelete='restrict')
    zip_applicability = fields.Selection(
        selection_add=[('test_uninstall_default', "Set default"), ('test_uninstall_cascade', "Cascade")],
        ondelete={'test_uninstall_default': 'set default', 'test_uninstall_cascade': 'cascade'},
    )
    test_uninstall_selection = fields.Selection([('keep', "Keep")])


class ResCountryExtension(models.Model):
    _inherit = 'res.country'

    # as if another module extended the field, and was uninstalled together with this one
    test_uninstall_selection = fields.Selection(selection_add=[('cascade', "Cascade")], ondelete={'cascade': 'cascade'})


class Test_UninstallChild(models.Model):
    """ Like the resource of a work center: the parent has no external id. """
    _name = 'test_uninstall.child'
    _description = 'Testing Uninstall Child'
    _inherits = {'res.partner.category': 'category_id'}

    category_id = fields.Many2one('res.partner.category', required=True, index=True, ondelete='restrict')


class Test_UninstallCopy(models.Model):
    """ The table of `groups_ids` is not in the external ids of this module, as base defines the field. """
    _name = 'test_uninstall.copy'
    _inherit = 'ir.embedded.actions'
    _description = 'Testing Uninstall Copy'


class ResCountryState(models.Model):
    _inherit = 'res.country.state'

    test_uninstall_category_id = fields.Many2one('res.partner.category', index='btree_not_null', ondelete='cascade')


class ResPartner(models.Model):
    _inherit = 'res.partner'

    test_uninstall_category_id = fields.Many2one('res.partner.category', index='btree_not_null', ondelete='restrict')


class ResUsers(models.Model):
    _inherit = 'res.users'

    _test_uninstall_res_user_unique_constraint = models.Constraint(
        'unique (password)',
        "Test uninstall unique constraint",
    )
    _test_uninstall_res_user_check_constraint = models.Constraint(
        'check (true)',
        "Test uninstall check constraint",
    )
    _test_uninstall_res_user_exclude_constraint = models.Constraint(
        'exclude (password with =)',
        "Test uninstall exclude constraint",
    )
    _test_uninstall_res_user_exclude_constraint_looooooooooooong_name = models.Constraint(
        'exclude (password with =)',
        "Test uninstall exclude constraint",
    )
