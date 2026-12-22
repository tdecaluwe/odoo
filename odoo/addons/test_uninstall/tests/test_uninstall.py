# Part of Odoo. See LICENSE file for full copyright and licensing details.
from odoo.fields import Command
from odoo.modules.registry import Registry
from odoo.tests import tagged
from odoo.tests.uninstall import UninstallCase
from odoo.tools.sql import table_columns, table_exists

MODULE = 'test_uninstall'


@tagged('post_install', '-at_install')
class TestUninstall(UninstallCase):
    """ Uninstall the module once, and check what happened to its data and to
    the records of a user that refer to its data. """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.ids = {data.name: data.res_id for data in cls.env['ir.model.data'].search([('module', '=', MODULE)])}
        cls.constraints_before = cls.count_constraints()
        Country = cls.env['res.country']
        State = cls.env['res.country.state']

        cls.user_state_id = State.create({'name': "User", 'code': 'U', 'country_id': cls.ids['country_used']}).id
        cls.env['ir.model.data'].create({
            'module': '__uninstall__', 'name': 'country_shared', 'model': 'res.country', 'res_id': cls.ids['country_shared'],
        })
        cls.attachment_ids = {
            name: cls.env['ir.attachment'].create({'name': name, 'raw': b'data', 'res_model': model, 'res_id': res_id}).id
            for name, model, res_id in [
                # a record of the user, that is dropped with its table instead of being deleted
                ('removed model', 'test_uninstall.model', cls.env['test_uninstall.model'].create({'name': "User"}).id),
                ('removed record', 'res.country', cls.ids['country_attachment']),
            ]
        }
        cls.archived_partner_id = cls.env['res.partner'].create({
            'name': "Archived", 'active': False, 'test_uninstall_category_id': cls.ids['category_many2one'],
        }).id
        cls.default_country_id, cls.cascade_country_id, cls.removed_field_country_id, cls.many2many_country_id = Country.create([
            {'name': "User default", 'code': 'U0', 'zip_applicability': 'test_uninstall_default'},
            {'name': "User cascade", 'code': 'U1', 'zip_applicability': 'test_uninstall_cascade'},
            {'name': "User removed field", 'code': 'U3', 'test_uninstall_selection': 'cascade'},
            {'name': "User many2many", 'code': 'U2', 'test_uninstall_category_ids': [Command.link(cls.ids['category_many2many'])]},
        ]).ids
        cls.cascade_state_id = State.create({
            'name': "User cascade", 'code': 'UC', 'country_id': cls.env.ref('base.be').id,
            'test_uninstall_category_id': cls.ids['category_cascade'],
        }).id
        cls.env['ir.model.data'].create({
            'module': '__uninstall__', 'name': 'state_cascade', 'model': 'res.country.state', 'res_id': cls.cascade_state_id,
        })
        cls.user_embedded_id = cls.env['ir.embedded.actions'].create({
            'name': "User", 'parent_action_id': cls.ids['window_used'], 'parent_res_model': 'res.country', 'python_method': 'action_archive',
        }).id
        cls.env['ir.model.data'].create({
            'module': '__uninstall__', 'name': 'embedded', 'model': 'ir.embedded.actions', 'res_id': cls.user_embedded_id,
        })
        children = cls.env['test_uninstall.child'].create([{'name': "Unused parent"}, {'name': "Used parent"}])
        cls.unused_parent_id, cls.used_parent_id = children.category_id.ids
        cls.env['res.partner'].create({'name': "User", 'category_id': [Command.link(cls.used_parent_id)]})
        cls.env['ir.model.data'].create({
            'module': '__uninstall__', 'name': 'child', 'model': 'test_uninstall.child', 'res_id': children[0].id,
        })
        cls.audit = cls.uninstall(MODULE)

    @classmethod
    def count_constraints(cls):
        cls.cr.execute(r"""
            SELECT COUNT(*) FROM pg_constraint
            WHERE conrelid = 'res_users'::regclass AND conname LIKE 'res\_users\_test\_uninstall\_%'
        """)
        return cls.cr.fetchone()[0]

    def get_record(self, model, name):
        return self.env[model].browse(self.ids[name]).exists()

    def test_leftovers(self):
        self.assertUninstalled(self.audit, known_leftovers=[
            # expected: a record of the user needs it, see test_record_needed_by_user
            'test_uninstall.country_used',
            # the same, see test_rule_protects_user
            'test_uninstall.window_used',
        ])

    def test_schema(self):
        self.assertNotIn('test_uninstall.model', self.env)
        self.assertFalse(self.env['ir.model'].search([('model', '=like', 'test_uninstall.%')]))
        self.assertFalse(self.env['ir.model.fields'].search([('name', '=like', 'test_uninstall_%')]))
        for table in (
            'test_uninstall_model', 'test_uninstall_line', 'res_users_test_uninstall_model_rel',
            'res_country_res_partner_category_rel', 'res_groups_test_uninstall_copy_rel',
        ):
            self.assertFalse(table_exists(self.cr, table), f"table {table} was not dropped")
        for table in ('res_country', 'res_country_state', 'res_partner'):
            self.assertFalse([column for column in table_columns(self.cr, table) if column.startswith('test_uninstall')])
        # the fields that every model has do not belong to the module
        self.assertLessEqual({'id', 'create_uid', 'write_date'}, set(table_columns(self.cr, 'res_users')))

    def test_constraints(self):
        self.assertEqual(self.constraints_before, 4)
        self.assertEqual(self.count_constraints(), 0)

    def test_data(self):
        """ Records that nothing refers to, or only records that are deleted first. """
        self.assertFalse(self.get_record('res.country', 'country_plain'))
        self.assertFalse(self.get_record('res.country.state', 'state_plain'))
        self.assertFalse(self.get_record('res.country.state', 'state_older'))

    def test_selection_ondelete(self):
        country = self.env['res.country'].browse(self.default_country_id)
        self.assertEqual(country.zip_applicability, 'required')
        self.assertFalse(self.env['res.country'].browse(self.cascade_country_id).exists())
        # the policy also applies when the field is removed with the value
        self.assertFalse(self.env['res.country'].browse(self.removed_field_country_id).exists())
        self.assertFalse(self.env['ir.model.fields.selection'].search([('value', '=like', 'test_uninstall_%')]))

    def test_shared_record(self):
        """ A record that another module knows remains, without the external id of the module. """
        country = self.get_record('res.country', 'country_shared')
        self.assertTrue(country)
        self.assertEqual(country._get_external_ids(), {country.id: ['__uninstall__.country_shared']})

    def test_record_needed_by_user(self):
        """ A record that a record of the user requires remains, with its external id. """
        country = self.get_record('res.country', 'country_used')
        self.assertEqual(self.env['res.country.state'].browse(self.user_state_id).country_id, country)
        self.assertEqual(self.env.ref('test_uninstall.country_used'), country)
        self.assertDeletionBlockedBy(self.audit, 'res.country', country.id, 'res_country_state_country_id_fkey')

    def test_reference_by_name(self):
        """ Attachments refer to their record by model name and id. """
        self.assertFalse(self.env['ir.attachment'].browse(self.attachment_ids['removed model']).exists())
        self.assertFalse(self.env['ir.attachment'].browse(self.attachment_ids['removed record']).exists())
        self.assertFalse(self.env['ir.model.data'].search([('module', '=', '__uninstall__'), ('name', '=', 'child')]))

    def test_referencing_record_created_first(self):
        """ The order of the deletions follows the references, not the creation. """
        self.assertFalse(self.get_record('res.country', 'country_newer'))
        self.assertFalse(self.audit.get_failures('res.country', self.ids['country_newer']))

    def test_cycle(self):
        """ The field that closes the cycle is about to be dropped. """
        self.assertFalse(self.get_record('res.country', 'country_cycle'))
        self.assertFalse(self.get_record('res.country.state', 'state_cycle'))

    def test_referenced_by_removed_many2one(self):
        """ A field that is about to be dropped prevents nothing. """
        self.assertFalse(self.get_record('res.partner.category', 'category_many2one'))
        self.assertTrue(self.env['res.partner'].browse(self.archived_partner_id).exists())

    def test_referenced_by_removed_many2many(self):
        self.assertFalse(self.get_record('res.partner.category', 'category_many2many'))
        self.assertTrue(self.env['res.country'].browse(self.many2many_country_id).exists())

    def test_cascade_by_removed_many2one(self):
        """ Removing a field does not delete the records of the user that have a value for it. """
        self.assertFalse(self.get_record('res.partner.category', 'category_cascade'))
        self.assertTrue(self.env['res.country.state'].browse(self.cascade_state_id).exists())
        self.assertEqual(self.env.ref('__uninstall__.state_cascade').id, self.cascade_state_id)

    def test_rule_ignored_for_module(self):
        """ The rules of the other modules do not protect the data of the module. """
        self.assertFalse(self.get_record('ir.embedded.actions', 'embedded_plain'))
        self.assertFalse(self.get_record('ir.actions.act_window', 'window_plain'))

    def test_rule_protects_user(self):
        """ They protect the records of the user, and thus what cannot be deleted without them. """
        self.assertTrue(self.env['ir.embedded.actions'].browse(self.user_embedded_id).exists())
        self.assertTrue(self.get_record('ir.actions.act_window', 'window_used'))
        self.assertIn('default embedded action', self.audit.get_failures('ir.actions.act_window', self.ids['window_used'])[-1].error)

    def test_parent_of_dropped_record(self):
        """ The parents of the records of a removed model go with them, unless they are used. """
        self.assertFalse(self.env['res.partner.category'].browse(self.unused_parent_id).exists())
        self.assertTrue(self.env['res.partner.category'].browse(self.used_parent_id).exists())


@tagged('post_install', '-at_install')
class TestReinstall(UninstallCase):

    def test_reinstall(self):
        old_record = self.env.ref('test_uninstall.model_data')
        self.uninstall(MODULE)
        self.assertNotIn('test_uninstall.model', self.env)
        self.install(MODULE)
        record = self.env.ref('test_uninstall.model_data')
        self.assertEqual(record.name, "Uninstall data")
        self.assertFalse(old_record is record)
        self.assertEqual(self.env.ref('test_uninstall.country_plain').code, 'X0')

    def test_rollback(self):
        """ The tests of the framework itself: module operations leave no trace. """
        registry = self.registry
        with self.rollback_module_operations():
            self.uninstall(MODULE)
            self.assertIsNot(self.registry, registry)
            self.assertFalse(table_exists(self.cr, 'test_uninstall_model'))
        self.assertIs(self.registry, registry)
        self.assertIs(Registry(self.cr.dbname), registry)
        self.assertEqual(self.env.ref('test_uninstall.model_data').name, "Uninstall data")
        self.assertEqual(self.env['ir.module.module']._get(MODULE).state, 'installed')


@tagged('-standard', 'uninstall_modules')
class TestUninstallModules(UninstallCase):
    """ Uninstall any installed module, with the modules that depend on it, on
    the data of the current database, which remains untouched::

        odoo-bin -d mydb --test-tags 'uninstall_modules[crm,stock]'
    """

    def test_uninstall_modules(self):
        names = [name for sign, names in self._test_params if sign == '+' for name in names.split(',')]
        if not names:
            self.skipTest("No module given, use --test-tags 'uninstall_modules[module1,module2]'")
        for name in names:
            with self.subTest(module=name), self.rollback_module_operations():
                self.assertUninstalled(self.uninstall(name))
