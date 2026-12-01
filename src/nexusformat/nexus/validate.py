# -----------------------------------------------------------------------------
# Copyright (c) 2025-2026, NeXpy Development Team.
#
# Distributed under the terms of the Modified BSD License.
#
# The full license is in the file COPYING, distributed with this software.
# -----------------------------------------------------------------------------
import logging
import re
import xml.etree.ElementTree as ET
from pathlib import Path

from . import NeXusError, NXentry, NXfield, NXgroup, NXlink, NXsubentry, nxopen
from .utils import (check_dimension_sizes, check_nametype,
                    get_contributed_base_classes, get_definitions,
                    get_log_level, get_logger, is_valid_bool, is_valid_char,
                    is_valid_char_or_number, is_valid_complex, is_valid_float,
                    is_valid_int, is_valid_iso8601, is_valid_name,
                    is_valid_number, is_valid_posint, is_valid_uint,
                    match_strings, merge_dicts, readaxes, strip_namespace,
                    truncate_path, xml_to_dict)

logger = get_logger()

validators = {}
extending = set()


def parse_nxdl(filepath):
    """
    Parses an NXDL file and returns its root element.

    Parameters
    ----------
    filepath : Path
        The path to the NXDL file.

    Returns
    -------
    root : ElementTree.Element
        The root element of the NXDL file with namespaces stripped.

    Raises
    ------
    NeXusError
        If the file cannot be read, is not well-formed XML, or does not
        have a <definition> root element.
    """
    try:
        root = ET.parse(filepath).getroot()
    except (ET.ParseError, OSError) as error:
        raise NeXusError(f'Unable to parse NXDL file "{filepath}": {error}')
    strip_namespace(root)
    if root.tag != 'definition':
        raise NeXusError(
            f'The NXDL file "{filepath}" does not contain the correct '
            'root tag.')
    return root


def is_true(value):
    """
    Returns True if an NXDL boolean attribute value is true.
    """
    return str(value).lower() in ('true', '1')


def valid_items(items, log=None):
    """
    Returns the items that are dictionaries, i.e., that are named elements.

    If an element in an NXDL file has no name, its contents are merged
    into the parent dictionary, so those entries are not dictionaries.
    """
    valid = {k: v for k, v in items.items() if isinstance(v, dict)}
    if log is not None and len(valid) < len(items):
        log('The NXDL file contains an element without a name',
            level='error')
    return valid


def get_validator(nxclass, definitions=None):
    """
    Retrieves a validator instance for a given NeXus class.

    Validators are stored in a global dictionary. If a validator has not
    already been created yet, it is created.

    Parameters
    ----------
    nxclass : str
        The name of the NeXus class to retrieve a validator for.
    definitions : str, optional
        The path to the directory containing the NeXus base class
        definitions (default is None).

    Returns
    -------
    Validator
        A validator instance for the specified NeXus class.
    """
    if nxclass not in validators:
        validator = GroupValidator(nxclass, definitions=definitions)
        nxclass = validator.nxclass
        validators[nxclass] = validator
    elif (definitions is not None and
          Path(definitions).resolve() != validators[nxclass].definitions):
        validators[nxclass] = GroupValidator(nxclass, definitions=definitions)
    return validators[nxclass]


class Validator():

    def __init__(self, definitions=None):
        """
        Initializes a new Validator instance.
        """
        self.definitions = get_definitions(definitions=definitions)
        self.baseclasses = self.definitions / 'base_classes'
        if not self.baseclasses.exists():
            raise NeXusError(f'"{self.baseclasses}" does not exist')
        self.applications = self.definitions / 'applications'
        if not self.applications.exists():
            self.applications = None
        self.contributions = self.definitions / 'contributed_definitions'
        if not self.contributions.exists():
            self.contributions = None
        self.filepath = None
        self.parent = None
        self.logged_messages = []
        self.indent = 0

    def __repr__(self):
        stem = self.filepath.stem if self.filepath is not None else None
        return f'{self.__class__.__name__}({stem})'

    def is_valid_link(self, item):
        """
        Checks if the target to an external link exists.

        Parameters
        ----------
        item : NXlink or NXfield
            The item to check.

        Returns
        -------
        bool
            True if the target exists, False otherwise.
        """
        if item.is_external():
            target = f'{item._filename}[{item._target}]'
        else:
            target = item._target
        if item.exists():
            if not item.is_external() and isinstance(item, NXlink):
                try:
                    resolved = item.nxlink
                    if isinstance(resolved, NXlink) and not resolved.exists():
                        chain_target = (
                            f'{resolved._filename}[{resolved._target}]'
                            if resolved.is_external() else resolved._target)
                        self.log(f'This is a broken link to "{target}", '
                                 f'which itself links to "{chain_target}"',
                                 level='error')
                        return False
                except Exception:
                    pass
            if isinstance(item, NXfield):
                self.log(f'This field is linked to "{target}"', level='info')
            elif isinstance(item, NXgroup):
                self.log(f'This group is linked to "{target}"', level='info')
            return True
        else:
            self.log(f'This is a broken link to "{target}"', level='error')
            return False

    def check_occurrences(self, key, tag, occurrences):
        """
        Checks if the number of occurrences of a group is valid.

        Parameters
        ----------
        tag : str
            The XML tag of the group.
        occurrences : int
            The number of occurrences of the group.
        """
        recommended = False
        minOccurs = None
        if '@minOccurs' in tag:
            try:
                minOccurs = int(tag['@minOccurs'])
            except ValueError:
                pass
        if minOccurs is None:
            if tag.get('@optional') == 'true':
                minOccurs = 0
            elif tag.get('@recommended') == 'true':
                minOccurs = 0
                recommended = True
            else:
                minOccurs = 1
        if occurrences == 0 and minOccurs > 0:
            self.log(f'This required {key} is not in the NeXus file',
                     level='error')
        elif occurrences == 0 and recommended:
            self.log(f'This recommended {key} is not in the NeXus file',
                     level='warning')
        elif occurrences == 0:
            self.log(f'This optional {key} is not in the NeXus file')
        if '@maxOccurs' in tag:
            try:
                maxOccurs = int(tag['@maxOccurs'])
            except ValueError:
                maxOccurs = None
            if maxOccurs is not None and occurrences > maxOccurs:
                self.log(f'This {key} has more occurrences than allowed',
                         level='error')

    def log(self, message, level='info', indent=None):
        """
        Logs a message with a specified level and indentation.

        Parameters
        ----------
        message : str
            The message to be logged.
        level : str, optional
            The level of the message (default is 'info').
        indent : int, optional
            The indentation level of the message (default is None).
        """
        if indent is None:
            indent = self.indent
        self.logged_messages.append((message, level, indent))

    def output_log(self):
        """
        Outputs the logged messages and resets the log.

        This function iterates over the logged messages, counts the
        number of messages at each level, and logs each message using
        the log function. If the logger level is set to WARNING or ERROR
        and there are no messages at that level, the function resets the
        log and returns without logging any messages.
        """
        warning = 0
        error = 0
        for item in self.logged_messages:
            if item[1] == 'warning':
                warning += 1
            elif item[1] == 'error':
                error += 1
        if ((logger.level == logging.WARNING and warning == 0 and error == 0)
                or (logger.level == logging.ERROR and error == 0)):
            self.logged_messages = []
            return
        if self.parent is None:
            for message, level, indent in self.logged_messages:
                log(message, level=level, indent=indent)
        else:
            self.parent.logged_messages.extend(self.logged_messages)
        self.logged_messages = []


class GroupValidator(Validator):

    def __init__(self, nxclass, definitions=None):
        """
        Initializes the GroupValidator instance.

        Parameters
        ----------
        nxclass : str
            The name of the NeXus class for which to create a validator.
        definitions : str, optional
            The path to the directory containing the NeXus base class
            definitions (default is None).
        """
        super().__init__(definitions=definitions)
        self.nxclass = nxclass
        self.symbols = {}
        self.valid_class = False
        self.ignoreExtraAttributes = False
        self.ignoreExtraFields = False
        self.ignoreExtraGroups = False
        if self.nxclass is None or self.nxclass == 'NXgroup':
            self.xml_dict = None
            self.valid_class = False
        else:
            self.xml_dict = self.get_xml_dict()
        self.get_valid_fields()
        self.get_valid_groups()
        self.get_valid_attributes()

    def get_xml_dict(self):
        """
        Retrieves the root element of the NeXus class XML file.

        If the NeXus class is specified and the corresponding XML file
        exists, this method parses the file and returns its root
        element. Otherwise, it returns None.

        Returns
        -------
        root : ElementTree.Element or None
            The root element of the NeXus class definition XML file, or
            None if the class is not specified or the file does not
            exist.
        """
        class_path = None
        if self.nxclass:
            if Path(self.nxclass).exists():
                class_path = Path(self.nxclass)
                self.nxclass = Path(self.nxclass).stem.replace('.nxdl', '')
            else:
                class_path = self.baseclasses / (f'{self.nxclass}.nxdl.xml')
                if not class_path.exists():
                    if self.contributions is not None:
                        class_path = (
                            self.contributions / (f'{self.nxclass}.nxdl.xml'))

        if class_path is not None and class_path.exists():
            self.filepath = class_path.resolve()
            root = parse_nxdl(class_path)
            xml_dict = xml_to_dict(root)
            self.valid_class = True
            self.ignoreExtraAttributes = is_true(
                xml_dict.get('@ignoreExtraAttributes', False))
            self.ignoreExtraFields = is_true(
                xml_dict.get('@ignoreExtraFields', False))
            self.ignoreExtraGroups = is_true(
                xml_dict.get('@ignoreExtraGroups', False))
            if '@extends' in xml_dict:
                parent = xml_dict['@extends']
                if parent == self.nxclass or parent in extending:
                    raise NeXusError(
                        f'"{self.nxclass}" has a circular "extends" '
                        f'dependency on "{parent}"')
                extending.add(self.nxclass)
                try:
                    parent_validator = get_validator(
                        parent, definitions=self.definitions)
                    xml_extended_dict = parent_validator.get_xml_dict()
                finally:
                    extending.discard(self.nxclass)
                if xml_extended_dict is None:
                    raise NeXusError(
                        f'"{self.nxclass}" extends "{parent}", which does '
                        'not have a valid NXDL file')
                xml_dict = merge_dicts(xml_dict, xml_extended_dict)
            if 'symbols' in xml_dict:
                self.symbols = xml_dict['symbols'].get('symbol', {})
            else:
                self.symbols = {}
        else:
            xml_dict = None
            self.valid_class = False
        return xml_dict

    def get_valid_fields(self):
        """
        Retrieves valid fields from the NXDL file.

        This instantiates two dictionaries. The valid_fields dictionary
        contains fields that are defined in the NXDL file with fixed
        names. The partial_fields dictionary contains fields whose names
        have uppercase characters that can be substituted for the actual
        name in a NeXus file.
        """
        valid_fields = {}
        partial_fields = {}
        if self.xml_dict is not None:
            if 'field' not in self.xml_dict:
                self.valid_fields = valid_fields
                self.partial_fields = partial_fields
                return
            fields = valid_items(self.xml_dict['field'], self.log)
            for field in fields:
                nameType = check_nametype(fields[field])
                if nameType  == 'any':
                    valid_fields[field] = fields[field]
                    self.ignoreExtraFields = True
                elif nameType == 'partial':
                    partial_fields[field] = fields[field]
                    partial_fields[field]['@name'] = field
                elif nameType == 'specified':
                    valid_fields[field] = fields[field]
                else:
                    self.log(f'The NXDL file uses an invalid name type '
                             f'"{nameType}"', level='error')
        self.valid_fields = valid_fields
        self.partial_fields = partial_fields

    def get_valid_groups(self):
        """
        Retrieves valid groups from the NXDL file.

        This instantiates two dictionaries. The valid_groups dictionary
        contains groups that are defined in the NXDL file with fixed
        names. The partial_groups dictionary contains groups whose names
        have uppercase characters that can be substituted for the actual
        name in a NeXus file
        """
        valid_groups = {}
        partial_groups = {}
        if self.xml_dict is not None:
            if 'group' not in self.xml_dict:
                self.valid_groups = valid_groups
                self.partial_groups = partial_groups
                return
            groups = valid_items(self.xml_dict['group'], self.log)
            for group in groups:
                nameType = check_nametype(groups[group])
                if nameType =='any':
                    valid_groups[group] = groups[group]
                    self.ignoreExtraGroups = True
                elif nameType == 'partial':
                    partial_groups[group] = groups[group]
                    partial_groups[group]['@name'] = group
                elif nameType == 'specified':
                    valid_groups[group] = groups[group]
                else:
                    self.log(f'The NXDL file uses an invalid name type '
                             f'"{nameType}"', level='error')
        self.valid_groups = valid_groups
        self.partial_groups = partial_groups

    def get_valid_attributes(self):
        """
        Retrieves valid group attributes from the NXDL file.

        This instantiates two dictionaries. The valid_attributes
        dictionary contains attributes that are defined in the NXDL file
        with fixed names. The partial_attributes dictionary contains
        attributes whose names have uppercase characters that can be
        substituted for the actual name in a NeXus file
        """
        valid_attributes = {}
        partial_attributes = {}
        if self.xml_dict is not None:
            if 'attribute' not in self.xml_dict:
                self.valid_attributes = valid_attributes
                self.partial_attributes = partial_attributes
                return
            attributes = valid_items(self.xml_dict['attribute'], self.log)
            for attribute in attributes:
                nameType = check_nametype(attributes[attribute])
                if nameType == 'any':
                    valid_attributes[attribute] = attributes[attribute]
                    self.ignoreExtraAttributes = True
                elif nameType == 'partial':
                    partial_attributes[attribute] = attributes[attribute]
                    partial_attributes[attribute]['@name'] = attribute
                elif nameType == 'specified':
                    valid_attributes[attribute] = attributes[attribute]
                else:
                    self.log(f'The NXDL file uses an invalid name type '
                             f'"{nameType}"', level='error')
        self.valid_attributes = valid_attributes
        self.partial_attributes = partial_attributes

    def check_data(self, group):
        """
        Checks that the signal and axes are present in the group.

        This method also checks that the axes have the correct length
        and that the axis sizes match the signal shape.

        Parameters
        ----------
        group : NXgroup
            The group to be checked.
        """
        signal_field = None
        if 'signal' in group.attrs:
            signal = group.attrs['signal']
            if signal in group.entries:
                self.log(f'Signal "{signal}" is present in the group',
                         level='info')
                signal_field = group[signal]
            else:
                self.log(f'Signal "{signal}" is not present in the group',
                         level='warning')
                signal = None
        else:
            self.log('"@signal" is not present in the group', level='error')
            signal = None
        if 'axes' in group.attrs:
            axes = readaxes(group.attrs['axes'])
            if signal in group and group[signal].exists():
                if len(axes) != group[signal].ndim:
                    self.log('"@axes" length does not match the signal rank',
                             level='error')
                else:
                    self.log('"@axes" has the correct length')
            for i, axis in enumerate(axes):
                if axis in group.entries:
                    self.log(f'Axis "{axis}" is present in the group',
                             level='info')
                    axis_field = group[axis]
                    if (signal in group and group[signal].exists()
                            and isinstance(signal_field, NXfield)
                            and isinstance(axis_field, NXfield)
                            and i < len(signal_field.shape)
                            and len(axis_field.shape) > 0):
                        if check_dimension_sizes(
                            [signal_field.shape[i], axis_field.shape[0]]):
                            self.log(f'Axis "{axis}" size is consistent '
                                     'with the signal shape', level='info')
                        else:
                            self.log(f'Axis "{axis}" size is inconsistent '
                                     'with the signal shape', level='error')
                elif axis != '.':
                    self.log(f'Axis "{axis}" is not present in the group',
                             level='error')
        else:
            self.log('"@axes" is not present in the group', level='warning')

    def reset_symbols(self):
        """
        Resets all symbols dictionaries to be empty.

        This is used to initialize the dictionaries before validating
        a NeXus group.
        """
        for symbol in self.symbols:
            self.symbols[symbol] = {}

    def check_symbols(self, indent=None):
        """
        Checks the values of all symbols in the symbols dictionary.

        This checks for consistency of values of all symbols in the
        symbols dictionary. If the values are all the same, a message is
        logged at the "info" level. If the values are not all the same,
        but all differ by at most 1, a message is logged at the "info"
        level. Otherwise, a message is logged at the "warning" level.

        Parameters
        ----------
        indent : int, optional
            The indentation level for logging (default is 0).
        """
        if indent is not None:
            self.indent = indent
        for symbol in self.symbols:
            values = []
            for entry in [e for e in self.symbols[symbol] if e != 'doc']:
                values.append(self.symbols[symbol][entry])
            if not values:
                continue
            if len(set(values)) == 1:
                self.log(f'All values for "{symbol}" are the same')
                self.indent += 1
                for entry in self.symbols[symbol]:
                    self.log(f'{entry}: {self.symbols[symbol][entry]}')
                self.indent -= 1
            elif check_dimension_sizes(values):
                self.log(f'All values for "{symbol}" are the same (to ±1)')
                self.indent += 1
                for entry in self.symbols[symbol]:
                    self.log(f'{entry}: {self.symbols[symbol][entry]}')
                self.indent -= 1
            else:
                self.log(f'Values for "{symbol}" are not unique',
                         level='warning')
                self.indent += 1
                for entry in self.symbols[symbol]:
                    self.log(f'{entry}: {self.symbols[symbol][entry]}',
                             level='warning')
                self.indent -= 1

    def check_in_parent(self, group):
        """
        Checks whether a group is allowed in its parent group by the
        parent's base class.

        Parameters
        ----------
        group : NXgroup
            The group whose name and class are to be checked.

        Returns
        -------
        list of tuple
            A list of (level, message) tuples describing the result. It
            is empty if the group has no parent or is an NXroot group.
        """
        parent_group = group.nxgroup
        if group.nxclass == 'NXroot' or parent_group is None:
            return []
        return self.check_group_in_class(parent_group.nxclass, group.nxname,
                                         group.nxclass)

    def check_group_in_class(self, parent_class, name, nxclass):
        """
        Checks whether a group is allowed in a parent group of a given
        base class.

        Parameters
        ----------
        parent_class : str
            The name of the base class of the parent group.
        name : str or None
            The name of the group. If it is None, only the class of the
            group is checked.
        nxclass : str
            The base class of the group.

        Returns
        -------
        list of tuple
            A list of (level, message) tuples describing the result.
        """
        results = []
        parent_validator = get_validator(parent_class,
                                         definitions=self.definitions)
        parsed = False
        if name is not None and name in parent_validator.valid_groups:
            cls = parent_validator.valid_groups[name].get('@type')
            if cls is not None and nxclass != cls:
                results.append(('error',
                                f'{name} should have a class of '
                                f'{cls}, not {nxclass}'))
            parsed = True
        elif name is not None and parent_validator.partial_groups:
            for partial_name in parent_validator.partial_groups:
                if match_strings(partial_name, name):
                    results.append(('info',
                                    f'This group name matches "{partial_name}"'
                                    f', which is allowed in {parent_class}'))
                    parsed = True
        if not parsed:
            partial_classes = [group.get('@type') for group
                               in parent_validator.partial_groups.values()]
            if (nxclass in parent_validator.valid_groups
                    or (name is None and nxclass in partial_classes)):
                results.append(('info', 'This group is a valid class in '
                                f'{parent_class}'))
            elif parent_validator.ignoreExtraGroups:
                results.append(('info',
                                f'{nxclass} is not defined in {parent_class}. '
                                'Additional classes are allowed.'))
            else:
                results.append(('error',
                                f'{nxclass} is an invalid class in '
                                f'{parent_class}'))
        return results

    def validate(self, group, parent=None, indent=0, level=None):
        """
        Validates a given group against the NeXus standard.

        This function checks the validity of a group's name, class, and
        attributes. It also recursively validates the group's entries.

        Parameters
        ----------
        group : object
            The group to be validated.
        indent : int, optional
            The indentation level for logging (default is 0).
        level : str, optional
            The logging level (default is None).
        """
        self.parent = parent
        self.indent = indent
        if level is not None:
            logger.setLevel(get_log_level(level))
        self.log(f'{group.nxclass}: {group.nxpath}', level='all')
        self.indent += 1

        if group.nxclass == 'NXgroup':
            if getattr(parent, 'nxclass', None) == 'NXroot':
                self.log('This group has no NeXus base class assigned '
                         'and will not be inspected')
            else:
                self.log('This group has no NeXus base class assigned',
                         level='error')
            self.output_log()
            return

        if not is_valid_name(group.nxname):
            self.log(f'"{group.nxname}" is an invalid name', level='error')
        if isinstance(group, NXlink):
            if not self.is_valid_link(group):
                self.output_log()
                return
        if not self.valid_class:
            self.log(f'{group.nxclass} is not a valid base class',
                     level='error')
            self.output_log()
            return

        for level, message in self.check_in_parent(group):
            self.log(message, level=level)

        for attribute in group.attrs:
            if attribute == 'target':
                continue
            parsed = False
            if attribute in self.valid_attributes:
                self.log(
                    f'"@{attribute}" is a valid attribute in {group.nxclass}')
                parsed = True
            elif self.partial_attributes:
                for partial_name in self.partial_attributes:
                    if match_strings(partial_name, attribute):
                        self.log(
                            f'"@{attribute}" matches "{partial_name}", '
                            f'which is allowed in {group.nxclass}')
                        parsed = True
            if not parsed:
                if self.ignoreExtraAttributes:
                    self.log(
                        f'"@{attribute}" is not defined as an attribute in '
                        f'{group.nxclass}. Additional attributes are allowed.')
                else:
                    self.log(
                        f'"@{attribute}" is not defined as an attribute'
                        f' in {group.nxclass}', level='warning')
        if group.nxclass == 'NXdata':
            self.check_data(group)

        self.reset_symbols()
        for entry in group.entries:
            item = group.entries[entry]
            if isinstance(item, NXfield):
                if entry in self.valid_fields:
                    tag = self.valid_fields[entry]
                else:
                    tag = None
                    for partial_name in self.partial_fields:
                        if match_strings(partial_name, entry):
                            tag = self.partial_fields[partial_name]
                            break
                field_validator.validate(tag, item, parent=self,
                                         indent=self.indent)
            elif isinstance(item, NXgroup):
                validator = get_validator(item.nxclass,
                                          definitions=self.definitions)
                validator.validate(item, parent=self, indent=self.indent)
        self.check_symbols()
        self.output_log()
        self.indent -= 1


class FieldValidator(Validator):

    def __init__(self):
        """
        Initializes a FieldValidator instance.
        """
        super().__init__()

    def check_type(self, field, dtype):
        """
        Checks the data type of a given field.

        Parameters
        ----------
        field : object
            The field to be validated.
        dtype : str
            The NeXus data type to validate against.
        """
        if dtype == 'NX_DATE_TIME':
            if is_valid_iso8601(field.nxvalue):
                self.log('The field value is a valid NX_DATE_TIME')
            else:
                self.log('The field value is not a valid NX_DATE_TIME',
                         level='warning')
        elif dtype == 'NX_INT':
            if is_valid_int(field.dtype):
                self.log('The field value is a valid NX_INT')
            else:
                self.log('This field is not a valid NX_INT', level='warning')
        elif dtype == 'NX_FLOAT':
            if is_valid_float(field.dtype):
                self.log('The field value is a valid NX_FLOAT')
            else:
                self.log('The field value is not a valid NX_FLOAT',
                         level='warning')
        elif dtype == 'NX_BOOLEAN':
            if is_valid_bool(field.dtype):
                self.log('The field value is a valid NX_BOOLEAN')
            else:
                self.log('The field value is not a valid NX_BOOLEAN',
                         level='warning')
        elif dtype == 'NX_CHAR':
            if is_valid_char(field.dtype):
                self.log('The field value is a valid NX_CHAR')
            else:
                self.log('The field value is not a valid NX_CHAR',
                         level='warning')
        elif dtype == 'NX_CHAR_OR_NUMBER':
            if is_valid_char_or_number(field.dtype):
                self.log('The field value is a valid NX_CHAR_OR_NUMBER')
            else:
                self.log('The field value is not a valid NX_CHAR_OR_NUMBER',
                         level='warning')
        elif dtype == 'NX_COMPLEX':
            if is_valid_complex(field.dtype):
                self.log('The field value is a valid NX_COMPLEX value')
            else:
                self.log('The field value is not a valid NX_COMPLEX value',
                         level='warning')
        elif dtype == 'NX_PCOMPLEX':
            if is_valid_complex(field.dtype):
                self.log('The field value is a valid NX_PCOMPLEX value')
            else:
                self.log('The field value is not a valid NX_PCOMPLEX value',
                         level='warning')
        elif dtype == 'NX_NUMBER':
            if is_valid_number(field.dtype):
                self.log('The field value is a valid NX_NUMBER')
            else:
                self.log('The field value is not a valid NX_NUMBER',
                         level='warning')
        elif dtype == 'NX_POSINT':
            if is_valid_posint(field.dtype):
                self.log('The field value is a valid NX_POSINT')
            else:
                self.log('The field value is not a valid NX_POSINT',
                         level='warning')
        elif dtype == 'NX_UINT':
            if is_valid_uint(field.dtype):
                self.log('The field value is a valid NX_UINT')
            else:
                self.log('The field value is not a valid NX_UINT',
                         level='warning')

    def check_dimensions(self, field, dimensions):
        """
        Checks the field dimensions against the specified dimensions.

        Note that inconsistencies with the NeXus definition are not
        listed as warnings, because this aspect of the NeXus standard
        needs to be revised.

        Parameters
        ----------
        field :
            The field to check dimensions for.
        dimensions :
            The base class attribute containing the dimensions to check
            against.
        """
        if 'rank' in dimensions:
            rank = dimensions['rank']
            if rank in self.parent.symbols:
                self.parent.symbols[rank].update({field.nxname: field.ndim})
            else:
                try:
                    rank = int(dimensions['rank'])
                except ValueError:
                    return
                if field.ndim == rank:
                    self.log(f'The field has the correct rank of {rank}')
                else:
                    self.log(f'The field has rank {field.ndim}, '
                             f'should be {rank}')
        if 'dim' in dimensions:
            for i, s in dimensions['dim'].items():
                required = dimensions.get('required', {}).get(i, 'true')
                if len(field.shape) < i and required in ('false', '0'):
                    continue
                if s in self.parent.symbols:
                    if len(field.shape) > i-1:
                        self.parent.symbols[s].update(
                            {field.nxname: field.shape[i-1]})
                    else:
                        self.log(
                            f'The field rank is {len(field.shape)}, '
                            f'but the dimension index of "{s}" = {i}')
                else:
                    try:
                        s = int(s)
                    except ValueError:
                        pass
                    if len(field.shape) >= i and field.shape[i-1] == s:
                        self.log(f'The field has the correct size of {s}')
                    else:
                        self.log(f'The field has size {field.shape}, '
                                 f'should be {s}')

    def check_enumeration(self, field, enumerations):
        """
        Checks if a field's value is a valid member of an enumerated list.

        Parameters
        ----------
        field :
            The field to check the value for.
        enumerations :
            The list of valid enumerated values.
        """
        try:
            is_member = field.nxvalue in enumerations
        except ValueError:  # array values have no unambiguous membership
            is_member = False
        if is_member:
            self.log(
                'The field value is a member of the enumerated list')
        else:
            self.log(
                'The field value is not a member of the enumerated list',
                level='error')

    def check_attributes(self, field, attributes=None, units=None):
        """
        Checks the attributes of a given field.

        Parameters
        ----------
        field :
            The field to check attributes for.
        units : optional
            The units of the field. If provided, checks if the units are
            specified in the field attributes.
        """
        if 'signal' in field.attrs:
            self.log(
                'Using "signal" as a field attribute is no longer valid. '
                'Use the group attribute "signal"', level='warning')
        elif 'axis' in field.attrs:
            self.log('Using "axis" as a field attribute is no longer valid. '
                     'Use the group attribute "axes"', level='warning')
        if 'units' in field.attrs:
            if units:
                self.log(
                    f'"{field.attrs["units"]}" are specified '
                    f'as units of {units}')
            else:
                self.log(f'"{field.attrs["units"]}" are specified as units')
        elif units:
            self.log(f'Units of {units} not specified', level='warning')
        checked_attributes = ['axis', 'signal', 'units']
        if attributes:
            for attr in attributes:
                if attr in field.attrs:
                    self.log(f'The defined attribute "@{attr}" is present')
                    checked_attributes.append(attr)
                elif ('@nameType' in attributes[attr] and
                      attributes[attr]['@nameType'] == 'partial'):
                    for field_attribute in field.attrs:
                        if match_strings(attr, field_attribute):
                            self.log(
                                f'"@{field_attribute}" matches the defined '
                                f'attribute "{attr}"')
                            checked_attributes.append(attr)
                            checked_attributes.append(field_attribute)
                if attr not in checked_attributes:
                    self.log(
                        f'The defined attribute "@{attr}" is not present')
        for attr in [a for a in field.attrs if a not in checked_attributes]:
            self.log(f'The attribute "@{attr}" is present')

    def validate(self, tag, field, parent=None, link=False, indent=0):
        """
        Validates a field in a NeXus group.

        Parameters
        ----------
        tag : dict
            A dictionary containing information about the field.
        field : object
            The field to be validated.
        parent : object, optional
            The parent object. Defaults to None.
        link : bool, optional
            True if the field is required to be a link. Defaults to
            False.
        indent : int, optional
            The indentation level. Defaults to 0.
        """
        self.parent = parent
        self.indent = indent
        group = field.nxgroup
        if isinstance(field, NXlink):
            self.log(f'Link: {field.nxpath}', level='all')
        else:
            self.log(f'Field: {field.nxpath}', level='all')
        self.indent += 1
        if tag is not None and field.exists():
            self.check_occurrences('field', tag, 1)
        elif tag is not None:
            self.check_occurrences('field', tag, 0)
        if not is_valid_name(field.nxname):
            self.log(f'"{field.nxname}" is an invalid name', level='error')
        if link and not isinstance(field, NXlink):
            self.log('This field is not a link as required', level='error')
        if isinstance(field, NXlink):
            if not self.is_valid_link(field):
                self.output_log()
                return
        if tag is None:
            if self.parent.ignoreExtraFields is True:
                self.log(f'This field is not defined in {group.nxclass} '
                         'groups, but additional fields are allowed')
            else:
                self.log(f'This field is not defined in {group.nxclass}',
                         level='warning')
        else:
            if '@name' in tag:
                self.log(f'This field name matches "{tag["@name"]}", '
                         f'which is allowed in {group.nxclass}')
            else:
                self.log(f'This is a valid field in {group.nxclass}')
            if '@deprecated' in tag:
                self.log(f'This field is now deprecated. {tag["@deprecated"]}',
                         level='warning')
            if field.exists():
                if '@type' in tag:
                    self.check_type(field, tag['@type'])
                if 'dimensions' in tag:
                    self.check_dimensions(field, tag['dimensions'])
                if 'enumeration' in tag:
                    self.check_enumeration(field, tag['enumeration'])
                if 'attribute' in tag:
                    attributes = tag['attribute']
                else:
                    attributes = None
                if '@units' in tag:
                    units = tag['@units']
                else:
                    units = None
                self.check_attributes(field, attributes=attributes,
                                      units=units)
        self.output_log()


field_validator = FieldValidator()


class FileValidator(Validator):

    def __init__(self, filename, definitions=None):
        """
        Initializes a FileValidator instance.

        Parameters
        ----------
        filename : str
            The path to the NeXus file to validate.
        definitions : str, optional
            The path to the directory containing the NeXus base class
            definitions (default is None).
        """
        super().__init__(definitions=definitions)
        self.filepath = Path(filename).resolve()

    def validate(self, path=None):
        """
        Validates a NeXus file by walking through its tree structure.

        Each group is validated by its corresponding GroupValidator.

        Parameters
        ----------
        path : str, optional
            The path to the group to start validation from (default is
            None, which means the entire file will be validated).
        """
        with nxopen(self.filepath) as root:
            if path:
                parent_group = root[path]
            else:
                parent_group = root
            if not isinstance(parent_group, NXgroup):
                logger.error(f'{parent_group.nxpath} is not a NeXus group')
                return
            validator = get_validator(parent_group.nxclass,
                                      definitions=self.definitions)
            validator.validate(parent_group, parent=self)
        self.output_log()


def validate_file(filename, path=None, definitions=None):
    """
    Validates a NeXus file by walking through its tree structure.

    Each group is validated by its corresponding GroupValidator.

    Parameters
    ----------
    filename : str
        The path to the NeXus file to validate.
    path : str, optional
        The path to the group to start validation from (default is
        None, which means the entire file will be validated).
    definitions : str, optional
        The path to the directory containing the NeXus base class
        definitions (default is None).

    Returns
    -------
    tuple
        A tuple containing the total number of warnings and errors
        encountered while validating the file.
    """
    if not Path(filename).exists():
        logger.error(f'File "{filename}" does not exist')
        return
    if path is None:
        path = '/'

    try:
        validator = FileValidator(filename, definitions=definitions)
    except NeXusError as e:
        logger.error(e)
        return

    log_header(validator, filename=filename, path=path)

    try:
        validator.validate(path)
    except NeXusError as e:
        logger.error(e)
        return

    return log_summary()


class ApplicationValidator(Validator):

    def __init__(self, application, definitions=None):
        """
        Initializes an ApplicationValidator instance.

        Parameters
        ----------
        application : str
            The name of the application definition to load.
        definitions : str, optional
            The path to the directory containing the NeXus base class
            definitions (default is None).
        """
        super().__init__(definitions=definitions)
        self.symbols = {}
        self.xml_dict = self.load_application(application)

    def load_application(self, application, seen=None):
        """
        Loads an application definition from an XML file.

        Parameters
        ----------
        application : str, optional
            The name of the application to be loaded. If not provided,
            the application name stored in the instance will be used.

        Returns
        -------
        dict
            A dictionary representation of the application definition.
        """
        if seen is None:
            seen = []
        if Path(application).is_file():
            app_path = Path(application).resolve()
        elif self.applications is not None:
            app_path = self.applications / (f'{application}.nxdl.xml')
            if not app_path.exists() and self.contributions is not None:
                app_path = self.contributions / (f'{application}.nxdl.xml')
        elif self.contributions is not None:
            app_path = self.contributions / (f'{application}.nxdl.xml')
        else:
            app_path = None
        if app_path is None or not app_path.exists():
            raise NeXusError(
                f'The application definition "{application}" does not exist')
        if app_path.resolve() in seen:
            raise NeXusError(
                f'The application definition "{application}" has a '
                'circular "extends" dependency')
        seen.append(app_path.resolve())
        xml_root = parse_nxdl(app_path)
        symbols = xml_root.find('symbols')
        if symbols is not None:
            self.symbols.update(xml_to_dict(symbols).get('symbol', {}))
        group = xml_root.find('group')
        if group is None:
            raise NeXusError(
                f'The application definition "{application}" does not '
                'contain a <group> element')
        xml_dict = xml_to_dict(group)
        extends = xml_root.attrib.get('extends', 'NXobject')
        if extends != 'NXobject':
            xml_extended_dict = self.load_application(extends, seen=seen)
            xml_dict = merge_dicts(xml_extended_dict, xml_dict)
        self.filepath = app_path.resolve()
        return xml_dict

    @property
    def violation_level(self):
        """
        The severity of a base class violation in the definition.

        Application definitions that have been approved by the NeXus
        advisory committee are in the "applications" folder of the
        definitions, and their violations are reported as warnings. The
        violations of any other definition, such as those in the
        "contributed_definitions" folder or outside the definitions
        directory, are reported as errors.
        """
        if (self.applications is not None
                and self.filepath.is_relative_to(self.applications.resolve())):
            return 'warning'
        return 'error'

    def check_base_class(self, group_validator, nxgroup):
        """
        Reports a violation if a group required by the application
        definition is not allowed in its parent by the parent's base
        class.

        The violation is logged with the level given by
        `violation_level`.

        Parameters
        ----------
        group_validator : GroupValidator
            A group validator used to check the group against its parent.
        nxgroup : NXgroup
            The group in the NeXus file to be checked.
        """
        for level, message in group_validator.check_in_parent(nxgroup):
            if level == 'error':
                self.log(f'{message}, but it is used by the application '
                         'definition', level=self.violation_level)

    def check_definition(self):
        """
        Checks the groups of the application definition against the
        base classes.

        Every group in the definition, including those inherited from
        an extended definition, is checked against the base class of the
        group that contains it. A group is reported if its class is not
        allowed in the parent class, if a fixed name is defined in the
        parent class with a different class, or if its class has no
        NXDL file. The root group of the definition has no parent and is
        only checked for having an NXDL file.

        Returns
        -------
        list of tuple
            A list of (message, path, severity) tuples. The severity is
            given by `violation_level`. An empty list means no
            violations were found.
        """
        results = []
        severity = self.violation_level

        def walk(xml_dict, parent_class, path):
            for key, tag in valid_items(xml_dict.get('group', {})).items():
                if '@type' in tag:
                    name, nxclass = key, tag['@type']
                else:
                    name, nxclass = None, key
                group_path = f'{path}/{name or nxclass}'
                if check_nametype(tag) != 'specified':
                    name = None
                if not get_validator(nxclass,
                                     definitions=self.definitions).valid_class:
                    results.append((f'{nxclass} is not a valid base class',
                                    group_path, severity))
                    continue
                group_validator = get_validator(parent_class,
                                                definitions=self.definitions)
                for level, message in group_validator.check_group_in_class(
                        parent_class, name, nxclass):
                    if level == 'error':
                        results.append((message, group_path, severity))
                walk(tag, nxclass, group_path)

        root_class = self.xml_dict.get('@type')
        root_path = ''
        if root_class is not None:
            root_path = f'/{self.xml_dict.get("@name", root_class)}'
            if not get_validator(root_class,
                                 definitions=self.definitions).valid_class:
                results.append((f'{root_class} is not a valid base class',
                                root_path, severity))
                return results
            walk(self.xml_dict, root_class, root_path)
        return results

    def validate_group(self, xml_dict, nxgroup, indent=0):
        """
        Validates a NeXus group against an XML definition.

        This function checks if the provided NeXus group matches the
        structure defined in the given XML dictionary. It recursively
        validates all subgroups and fields within the group, ensuring
        that the required components are present and correctly
        formatted.

        Parameters
        ----------
        xml_dict : dict
            The XML dictionary containing the definition of the group.
        nxgroup : NXgroup
            The NeXus group to be validated.
        indent : int, optional
            The current indentation level (default is 0).
        """
        self.indent = indent
        group_validator = get_validator(nxgroup.nxclass,
                                        definitions=self.definitions)
        group_validator.parent = self
        for key, value in xml_dict.items():
            if key in ('group', 'field', 'link'):
                value = valid_items(value, self.log)
            if key == 'group':
                for group in value:
                    tag = value[group]
                    if '@type' in tag:
                        name = group
                        group = tag['@type']
                        self.log(f'Group: {name}: {group}', level='all',
                                 indent=self.indent)
                        nxgroups = [g for g in nxgroup.component(group)
                                    if g.nxname == name]
                    else:
                        name = None
                        self.log(f'Group: {group}', level='all',
                                 indent=self.indent)
                        nxgroups = nxgroup.component(group)
                    self.indent += 1
                    self.check_occurrences('group', tag, len(nxgroups))
                    for i, nxsubgroup in enumerate(nxgroups):
                        if name:
                            if i != 0:
                                self.log(f'Group: {name}: {group}',
                                         level='all', indent=self.indent)
                            self.check_base_class(group_validator, nxsubgroup)
                            self.validate_group(value[name], nxsubgroup,
                                                indent=self.indent)
                        else:
                            if i != 0:
                                self.log(f'Group: {group}', level='all',
                                         indent=self.indent)
                            self.check_base_class(group_validator, nxsubgroup)
                            self.validate_group(tag, nxsubgroup,
                                                indent=self.indent)
                    self.indent -= 1
                    self.output_log()
            elif key == 'field' or key == 'link':
                for field in value:
                    tag = value[field]
                    if (field in nxgroup.entries
                            and isinstance(nxgroup[field], NXgroup)
                            and not isinstance(nxgroup[field], NXlink)):
                        self.log(f'{key.capitalize()}: {nxgroup.nxpath}/'
                                 f'{field}', level='all')
                        self.log(f'"{field}" is a group, not a field',
                                 level='error')
                        self.output_log()
                    elif field in nxgroup.entries:
                        group_validator.symbols.update(self.symbols)
                        field_validator.validate(tag, nxgroup[field],
                                                 link=(key=='link'),
                                                 parent=self,
                                                 indent=self.indent)
                    else:
                        field_path = nxgroup.nxpath + '/' + field
                        self.log(f'{key.capitalize()}: {field_path}',
                                 level='all')
                        self.indent += 1
                        self.check_occurrences('field', tag, 0)
                        self.indent -= 1
                        self.output_log()
        group_validator.check_symbols(indent=self.indent)
        group_validator.output_log()
        self.output_log()

    def validate(self, entry, level=None):
        """
        Validates a NeXus entry against an XML definition.

        This function checks if the provided NeXus entry matches the
        structure defined in the given XML dictionary. It recursively
        validates all subgroups and fields within the entry, ensuring
        that the required components are present and correctly
        formatted.

        Parameters
        ----------
        entry : object
            The NeXus entry to be validated.
        level : str, optional
            The logging level (default is None).
        """
        root = entry.nxroot
        nxpath = entry.nxpath
        if level is not None:
            logger.setLevel(get_log_level(level))
        self.validate_group(self.xml_dict, root[nxpath])
        self.output_log()


def validate_application(filename, path=None, application=None,
                         definitions=None):
    """
    Validates a NeXus entry against an application definition.

    This function checks if the provided NeXus entry matches the
    structure defined in the given application definition. It
    recursively validates all subgroups and fields within the entry,
    ensuring that the required components are present and correctly
    formatted.

    Parameters
    ----------
    filename : str
        The path to the NeXus file to validate.
    path : str, optional
        The path to the group to start validation from (default is
        None, which means the entire file will be validated).
    application : str, optional
        The name of the application definition to validate against
        (default is None).
    definitions : str, optional
        The path to the directory containing the NeXus base class
        definitions (default is None).

    Returns
    -------
    tuple
        A tuple containing the total number of warnings and errors
        encountered while validating the file.
    """
    if not Path(filename).exists():
        logger.error(f'File "{filename}" does not exist')
        return
    try:
        with nxopen(filename) as root:
            if path is None:
                nxpath = root.NXentry[0].nxpath
            else:
                nxpath = path
            entry = root[nxpath]
            if not (isinstance(entry, NXentry)
                    or isinstance(entry, NXsubentry)):
                logger.error(
                    f'Path "{nxpath}" is not a NXentry or NXsubentry group')
                return
            elif application is None and 'definition' in entry:
                application = entry['definition'].nxvalue
            elif application is None:
                logger.error(
                    f'No application definition is defined in "{nxpath}"')
                return

            try:
                validator = ApplicationValidator(application,
                                                 definitions=definitions)
            except NeXusError as e:
                logger.error(e)
                return

            log_header(validator, filename, nxpath, application)

            lint_results = lint_nxdl(validator.filepath,
                                     definitions=definitions)
            lint_results += validator.check_definition()
            if lint_results:
                n_errors = sum(
                    1 for _, _, sev in lint_results if sev == 'error')
                n_warnings = sum(
                    1 for _, _, sev in lint_results if sev == 'warning')
                issues = []
                if n_errors:
                    issues.append(f'{n_errors} error(s)')
                if n_warnings:
                    issues.append(f'{n_warnings} warning(s)')
                if Path(application).exists():
                    nxlint_cmd = f'nxlint {application}'
                elif definitions:
                    nxlint_cmd = f'nxlint -d {definitions} {application}'
                else:
                    nxlint_cmd = f'nxlint {application}'
                logger.warning(
                    f'The application definition has '
                    f'{" and ".join(issues)} that may affect validation. '
                    f'Run \'{nxlint_cmd}\' for details.')

            validator.validate(entry)
    except NeXusError as e:
        logger.error(e)
        return

    return log_summary()


def check_application(application, definitions=None):
    """
    Checks an application definition against the NeXus base classes.

    Each group in the application definition is checked against the base
    class of the group that contains it, so that the definition does not
    use groups that the base classes do not allow.

    Parameters
    ----------
    application : str or Path
        The name of the application definition or the path to its NXDL
        file.
    definitions : str or Path, optional
        The path to the directory containing the NeXus definitions
        (default is None).

    Returns
    -------
    list of tuple
        A list of (message, path, severity) tuples, where path is the
        location of the group within the definition. An empty list means
        no violations were found.
    """
    if Path(application).is_file():
        filepath = Path(application)
    else:
        filepath = (get_definitions(definitions=definitions) / 'base_classes'
                    / f'{application}.nxdl.xml')
    try:
        if (filepath.is_file()
                and parse_nxdl(filepath).get('category') == 'base'):
            return []
        validator = ApplicationValidator(application, definitions=definitions)
        return validator.check_definition()
    except NeXusError as e:
        return [(str(e), '', 'error')]


def lint_nxdl(filepath, definitions=None):
    """
    Checks an NXDL file for structural errors.

    Performs validation using lxml against the nxdl.xsd schema file, if
    it is present in the definitions directory, and also checks for the
    most common NXDL authoring errors: nested <field> elements.

    Parameters
    ----------
    filepath : str or Path
        Path to the NXDL file to lint.
    definitions : str or Path, optional
        Path to the NeXus definitions directory (used to locate nxdl.xsd).
        Defaults to the bundled definitions.

    Returns
    -------
    list of tuple
        A list of (message, location_hint, severity) tuples where severity is
        'error' or 'warning'. An empty list means no issues were found.
    """
    filepath = Path(filepath)
    results = []
    if not filepath.exists():
        stem = filepath.stem if filepath.suffix else filepath.name
        if stem.endswith('.nxdl'):
            stem = stem[:-5]
        defs = get_definitions(definitions=definitions)
        for search_dir in [defs / 'applications',
                           defs / 'contributed_definitions',
                           defs / 'base_classes']:
            candidate = search_dir / f'{stem}.nxdl.xml'
            if candidate.exists():
                filepath = candidate
                if (search_dir.name == 'contributed_definitions' and
                        stem in get_contributed_base_classes(defs)):
                    results.append(
                        (f'The base class "{stem}" is in the contributed '
                         f'definitions', '', 'warning'))
                break
        else:
            return [(f'NXDL definition "{stem}" not found in the definitions '
                     f'directory', '', 'error')]
    from lxml import etree as lxml_etree

    filepath = filepath.resolve()

    try:
        doc = lxml_etree.parse(str(filepath))
    except lxml_etree.XMLSyntaxError as e:
        return [(f'XML syntax error: {e}', str(filepath), 'error')]

    def walk(elem):
        if callable(elem.tag):  # skip comments, PIs, and other non-elements
            return
        local = elem.tag.split('}')[-1] if '}' in elem.tag else elem.tag
        if local == 'field':
            field_name = elem.get('name', '(unnamed)')
            for child in elem:
                if callable(child.tag):
                    continue
                child_local = (child.tag.split('}')[-1]
                               if '}' in child.tag else child.tag)
                if child_local == 'field':
                    child_name = child.get('name', '(unnamed)')
                    results.append((
                        f'Nested <field name="{child_name}"> inside '
                        f'<field name="{field_name}"> is not allowed; '
                        f'use <attribute> instead',
                        f'line {child.sourceline}', 'error'))
        for child in elem:
            walk(child)

    walk(doc.getroot())

    definitions_path = get_definitions(definitions=definitions)
    xsd_path = definitions_path / 'nxdl.xsd'
    if xsd_path.exists():
        try:
            schema = lxml_etree.XMLSchema(lxml_etree.parse(str(xsd_path)))
        except (lxml_etree.XMLSyntaxError, lxml_etree.XMLSchemaParseError,
                OSError) as e:
            results.append((f'Unable to load the schema "{xsd_path}": {e}',
                            '', 'warning'))
            schema = None
        if schema is not None and not schema.validate(doc):
            for err in schema.error_log:
                msg = re.sub(r'\{[^}]+\}', '', err.message)
                results.append((msg, f'line {err.line}', 'error'))

    results.sort(key=lambda r: int(r[1].split()[-1]) if r[1] else 0)
    return results


def inspect_base_class(base_class, definitions=None):
    """
    Prints the valid components of a NeXus base class.

    Parameters
    ----------
    base_class : str
        The name of the NeXus base class to inspect.
    definitions : str or Path, optional
        The path to the directory containing the NeXus base class
        definitions (default is None).
    """
    logger.setLevel(logging.INFO)

    try:
        validator = get_validator(base_class, definitions=definitions)
    except NeXusError as e:
        logger.error(e)
        return

    if validator.filepath is not None:
        log(f"\nValid components of the {base_class} base class")
        log(f"NXDL File: {truncate_path(validator.filepath)}\n")
    else:
        log(f'NXDL file for "{base_class}" does not exist')
        log(f"Definitions: {truncate_path(validator.definitions)}\n")
        return

    try:
        root = parse_nxdl(validator.filepath)
    except NeXusError as e:
        logger.error(e)
        return

    from pygments import highlight
    from pygments.formatters import TerminalFormatter
    from pygments.lexers import XmlLexer

    log(highlight(ET.tostring(root, encoding='unicode'), XmlLexer(),
                  TerminalFormatter()))


def inspect_application(application, definitions=None):
    """
    Prints the NXDL file of a NeXus application definition.

    Parameters
    ----------
    application : str or Path
        The name of the NeXus application definition to inspect or the
        path to its NXDL file.
    definitions : str or Path, optional
        The path to the directory containing the NeXus definitions
        (default is None).
    """
    logger.setLevel(logging.INFO)

    try:
        validator = ApplicationValidator(application, definitions=definitions)
        root = parse_nxdl(validator.filepath)
    except NeXusError as e:
        logger.error(e)
        return

    log(f"\nContents of the {Path(validator.filepath).stem[:-5]} "
        "application definition")
    log(f"NXDL File: {truncate_path(validator.filepath)}\n")

    from pygments import highlight
    from pygments.formatters import TerminalFormatter
    from pygments.lexers import XmlLexer

    log(highlight(ET.tostring(root, encoding='unicode'), XmlLexer(),
                  TerminalFormatter()))


def log(message, level='info', indent=0):
    """
    Logs a message at a specified level with optional indentation.

    Parameters
    ----------
    message : str
        The message to be logged.
    level : str, optional
        The level of the log message (default is 'info').
    indent : int, optional
        The number of spaces to indent the log message (default is 0).
    """
    if level == 'info':
        logger.info(f'{4*indent*" "}{message}')
    elif level == 'debug':
        logger.log(logging.DEBUG, f'{4*indent*" "}{message}')
    elif level == 'warning':
        logger.warning(f'{4*indent*" "}{message}')
        logger.total['warning'] += 1
    elif level == 'error':
        logger.error(f'{4*indent*" "}{message}')
        logger.total['error'] += 1
    elif level == 'all':
        logger.critical(f'{4*indent*" "}{message}')


def log_header(validator, filename=None, path=None, application=None):
    log("\n", level='all')
    if filename is not None:
        log(f"Filename: {filename}", level='all')
    if path is not None:
        log(f"Path: {path}", level='all')
    log(f"Definitions: {truncate_path(validator.definitions)}", level='all')
    if application and Path(application).exists():
        application = Path(application).stem[:-5]
    if application is not None:
        log(f"Application Definition: {application}", level='all')
        log(f"NXDL File: {truncate_path(validator.filepath)}", level='all')
    log("\n", level='all')
    logger.total = {'warning': 0, 'error': 0}


def log_summary():
    """
    Prints a summary of the total number of warnings and errors encountered
    during validation and returns the total counts.

    Returns
    -------
    tuple
        A tuple containing the total number of warnings and errors.
    """
    if logger.level <= logging.WARNING:
        log(f'\nTotal number of warnings: {logger.total["warning"]}',
            level='all')
        log(f'Total number of errors: {logger.total["error"]}\n', level='all')
    else:
        log(f'\nTotal number of errors: {logger.total["error"]}\n',
            level='all')

    return (logger.total['warning'], logger.total['error'])

