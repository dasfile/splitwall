# =============================================================================
# SplitWallToLayers
# =============================================================================
# Splits a multi-layer compound wall into individual single-layer walls,
# preserving hosted elements (doors, windows, and other components)
# with their original orientation and instance parameters.
#
# Environment : Autodesk Revit 2021–2025 + pyRevit 4.8+
#
# Credits:
#   Ivan Rodionov      — idea, prompt engineering, testing, validation
#   Google Gemini      — initial draft
#   Claude Sonnet 4.6  — developed to working state (Anthropic)
#
# License: MIT
#
# Development conversation (public):
#   https://claude.ai/share/8f6ba09e-4169-4a4d-a755-3cb23fbebcd7
# =============================================================================
# -*- coding: utf-8 -*-
import clr
clr.AddReference('RevitAPI')
from Autodesk.Revit.DB import *

from pyrevit import revit, DB, UI, forms
from System.Collections.Generic import List

doc = revit.doc
uidoc = revit.uidoc


def get_hosted_elements(wall):
    """Возвращает все FamilyInstance, хостом которых является стена."""
    hosted = []
    collector = FilteredElementCollector(doc).OfClass(FamilyInstance)
    for fi in collector:
        try:
            if fi.Host is not None and fi.Host.Id == wall.Id:
                hosted.append(fi)
        except Exception:
            pass
    return hosted


def find_target_wall_for_hosted(fi, new_walls, orientation, center_curve,
                                 layer_offsets_from_center):
    """
    Определяет, в какую из новых стен нужно вставить hosted-элемент.
    Логика: проецируем точку вставки на ось, перпендикулярную стене,
    и смотрим, в какой слой она попадает.
    layer_offsets_from_center — список (dist_from_center, wall_index),
    отсортированный по убыванию (снаружи → внутрь).
    Возвращает индекс стены в new_walls.
    """
    try:
        insert_pt = fi.Location.Point
    except Exception:
        # Если нет точки вставки — кладём в первую стену
        return 0

    # Проекция точки вставки на нормаль стены
    # dot product: насколько точка смещена вдоль orientation
    ref_pt = center_curve.GetEndPoint(0)
    vec = insert_pt - ref_pt
    proj = vec.DotProduct(orientation)  # смещение от центральной оси

    # Ищем слой, в диапазон которого попадает proj
    for idx, (lo, hi, wall_idx) in enumerate(layer_offsets_from_center):
        if lo <= proj <= hi:
            return wall_idx

    # Если не попали ни в один диапазон — ближайший
    best_idx = 0
    best_dist = float('inf')
    for idx, (lo, hi, wall_idx) in enumerate(layer_offsets_from_center):
        mid = (lo + hi) / 2.0
        d = abs(proj - mid)
        if d < best_dist:
            best_dist = d
            best_idx = wall_idx
    return best_idx


def copy_hosted_element(fi, target_wall):
    """
    Пересоздаёт hosted-элемент в target_wall.
    Копирует тип, точку вставки, ориентацию и базовые параметры.
    """
    try:
        symbol = fi.Symbol
        insert_pt = fi.Location.Point
        level_id = fi.LevelId

        # Создаём новый экземпляр
        new_fi = doc.Create.NewFamilyInstance(
            insert_pt,
            symbol,
            target_wall,
            doc.GetElement(level_id) if level_id != ElementId.InvalidElementId else None,
            Structure.StructuralType.NonStructural
        )

        # Воспроизводим ручные флипы оригинала.
        # flipHand / flipFacing — единственный корректный способ;
        # MirrorElement делает геометрическое зеркало всего элемента и не подходит.
        if fi.HandFlipped != new_fi.HandFlipped:
            new_fi.flipHand()
        if fi.FacingFlipped != new_fi.FacingFlipped:
            new_fi.flipFacing()

        # Копируем все параметры по экземпляру.
        # Пропускаем read-only, встроенные служебные (хост, уровень, фазы)
        # и параметры типа — они принадлежат символу, не экземпляру.
        SKIP_BIPS = {
            BuiltInParameter.ELEM_FAMILY_AND_TYPE_PARAM,
            BuiltInParameter.ELEM_FAMILY_PARAM,
            BuiltInParameter.ELEM_TYPE_PARAM,
            BuiltInParameter.FAMILY_LEVEL_PARAM,
            BuiltInParameter.FAMILY_BASE_LEVEL_PARAM,
            BuiltInParameter.PHASE_CREATED,
            BuiltInParameter.PHASE_DEMOLISHED,
            BuiltInParameter.HOST_ID_PARAM,
        }

        for src_p in fi.Parameters:
            # Пропускаем служебные built-in параметры
            try:
                bip = src_p.Id.IntegerValue
                if any(bip == int(s) for s in SKIP_BIPS):
                    continue
            except Exception:
                pass

            # Пропускаем параметры типа (не экземпляра)
            if src_p.IsReadOnly:
                continue

            # Ищем соответствующий параметр в новом элементе по Definition
            dst_p = new_fi.get_Parameter(src_p.Definition)
            if dst_p is None or dst_p.IsReadOnly:
                continue

            try:
                st = src_p.StorageType
                if st == StorageType.Double:
                    dst_p.Set(src_p.AsDouble())
                elif st == StorageType.Integer:
                    dst_p.Set(src_p.AsInteger())
                elif st == StorageType.String:
                    val = src_p.AsString()
                    if val is not None:
                        dst_p.Set(val)
                elif st == StorageType.ElementId:
                    dst_p.Set(src_p.AsElementId())
            except Exception:
                # Некоторые параметры формально не read-only,
                # но записать их нельзя (вычисляемые, связанные) — просто пропускаем
                pass

        return new_fi

    except Exception as e:
        print(u"Не удалось перенести элемент {}: {}".format(fi.Id, e))
        return None


def split_wall():
    # 1. Получаем выбранную стену
    selection = revit.get_selection()
    if not selection:
        forms.alert("Пожалуйста, выделите стену перед запуском скрипта.")
        return

    wall = selection[0]

    if not isinstance(wall, Wall):
        forms.alert("Выбранный элемент не является стеной!")
        return

    wall_type = wall.WallType
    cs = wall_type.GetCompoundStructure()

    if not cs or cs.LayerCount < 2:
        forms.alert("Выбранная стена не является многослойной!")
        return

    # 2. Математика смещений (находим центральную ось стены)
    loc_line_param = wall.get_Parameter(BuiltInParameter.WALL_KEY_REF_PARAM).AsInteger()
    offset_to_center = cs.GetOffsetForLocationLine(WallLocationLine(loc_line_param))

    orientation = wall.Orientation
    base_curve = wall.Location.Curve

    vec_to_center = orientation.Multiply(-offset_to_center)
    transform_to_center = Transform.CreateTranslation(vec_to_center)
    center_curve = base_curve.CreateTransformed(transform_to_center)

    wall_type_name = wall_type.get_Parameter(BuiltInParameter.ALL_MODEL_TYPE_NAME).AsString()

    # 3. Собираем hosted-элементы ДО удаления стены
    hosted_elements = get_hosted_elements(wall)

    new_walls = []
    # layer_ranges: список (dist_min, dist_max, wall_index) для поиска хоста
    layer_ranges = []

    with revit.Transaction("Разбить стену на слои (MyTools)"):
        total_width = cs.GetWidth()
        current_offset_from_ext = 0.0

        for i in range(cs.LayerCount):
            l_width = cs.GetLayerWidth(i)
            l_mat_id = cs.GetMaterialId(i)
            l_func = cs.GetLayerFunction(i)

            # --- А. Создаём новый тип стены ---
            new_type_name = u"{}_Слой_{}_{}мм".format(
                wall_type_name, i + 1, int(l_width * 304.8)
            )

            new_type = None
            for wt in FilteredElementCollector(doc).OfClass(WallType):
                wt_name = wt.get_Parameter(BuiltInParameter.ALL_MODEL_TYPE_NAME).AsString()
                if wt_name == new_type_name:
                    new_type = wt
                    break

            if not new_type:
                new_type = wall_type.Duplicate(new_type_name)
                single_layer = CompoundStructureLayer(l_width, l_func, l_mat_id)
                layer_list = List[CompoundStructureLayer]()
                layer_list.Add(single_layer)
                new_cs = CompoundStructure.CreateSimpleCompoundStructure(layer_list)
                new_type.SetCompoundStructure(new_cs)

            # --- Б. Вычисляем линию построения для этого слоя ---
            dist_from_ext = current_offset_from_ext + (l_width / 2.0)
            dist_from_center = (total_width / 2.0) - dist_from_ext

            vec_to_layer = orientation.Multiply(dist_from_center)
            layer_curve = center_curve.CreateTransformed(
                Transform.CreateTranslation(vec_to_layer)
            )

            # Диапазон слоя вдоль нормали (от центра стены)
            half = l_width / 2.0
            layer_ranges.append((dist_from_center - half, dist_from_center + half, i))

            # --- В. Строим новую стену ---
            level_id = wall.LevelId

            height_param = wall.get_Parameter(BuiltInParameter.WALL_USER_HEIGHT_PARAM)
            if height_param is not None:
                height = height_param.AsDouble()
            else:
                # FIX: запасной вариант — берём из BoundingBox
                bb = wall.get_BoundingBox(None)
                height = bb.Max.Z - bb.Min.Z if bb else 10.0

            new_wall = Wall.Create(
                doc, layer_curve, new_type.Id, level_id, height, 0.0, False, False
            )

            base_offset = wall.get_Parameter(BuiltInParameter.WALL_BASE_OFFSET).AsDouble()
            new_wall.get_Parameter(BuiltInParameter.WALL_BASE_OFFSET).Set(base_offset)

            top_level_id = wall.get_Parameter(BuiltInParameter.WALL_HEIGHT_TYPE).AsElementId()
            if top_level_id != ElementId.InvalidElementId:
                new_wall.get_Parameter(BuiltInParameter.WALL_HEIGHT_TYPE).Set(top_level_id)
                top_offset = wall.get_Parameter(BuiltInParameter.WALL_TOP_OFFSET).AsDouble()
                new_wall.get_Parameter(BuiltInParameter.WALL_TOP_OFFSET).Set(top_offset)

            new_walls.append(new_wall)
            current_offset_from_ext += l_width

        # --- Г. Переносим hosted-элементы ---
        transferred = 0
        for fi in hosted_elements:
            target_idx = find_target_wall_for_hosted(
                fi, new_walls, orientation, center_curve, layer_ranges
            )
            target_wall = new_walls[target_idx]
            result = copy_hosted_element(fi, target_wall)
            if result is not None:
                transferred += 1

        # --- Д. Удаляем исходную стену (и оригинальные hosted-элементы вместе с ней) ---
        doc.Delete(wall.Id)

    # --- Е. Соединяем геометрию в отдельной транзакции ---
    with revit.Transaction("Соединить слои стены (MyTools)"):
        for i in range(len(new_walls) - 1):
            try:
                JoinGeometryUtils.JoinGeometry(doc, new_walls[i], new_walls[i + 1])
            except Exception as e:
                print(u"Не удалось соединить слои {} и {}: {}".format(i, i + 1, e))

    forms.alert(
        u"Стена разбита на {} слоёв.\nПеренесено hosted-элементов: {} из {}.".format(
            len(new_walls), transferred, len(hosted_elements)
        ),
        title="MyTools"
    )


split_wall()
