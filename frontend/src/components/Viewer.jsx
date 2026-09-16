import React, { Suspense, useRef, useState, useMemo, useCallback, useEffect } from 'react';
import { Canvas, useThree } from '@react-three/fiber';
import {
  OrbitControls, Stage, useGLTF, useTexture, Environment,
  GizmoHelper, GizmoViewcube, GizmoViewport,
} from '@react-three/drei';
import * as THREE from 'three';
import { ELEMENT_NAME_RE } from '../constants/meshNames';

// Error boundary to catch Three.js / Canvas crashes
class ViewerErrorBoundary extends React.Component {
  constructor(props) {
    super(props);
    this.state = { hasError: false, error: null };
  }

  static getDerivedStateFromError(error) {
    return { hasError: true, error };
  }

  handleRetry = () => {
    this.setState({ hasError: false, error: null });
  };

  render() {
    if (this.state.hasError) {
      return (
        <div className="w-full h-full bg-slate-900 flex items-center justify-center">
          <div className="text-center space-y-4 p-8">
            <span className="text-5xl block text-red-400">&#x26A0;</span>
            <p className="text-lg font-medium text-slate-300">Model failed to load</p>
            <p className="text-sm text-slate-500 max-w-xs">
              {this.state.error?.message || 'An unexpected rendering error occurred.'}
            </p>
            <button
              onClick={this.handleRetry}
              className="px-5 py-2.5 bg-blue-600 hover:bg-blue-700 text-white text-sm font-semibold rounded-lg transition-colors"
            >
              Click to retry
            </button>
          </div>
        </div>
      );
    }
    return this.props.children;
  }
}

/**
 * Walk from the clicked Three.js object upward through ancestors to find
 * the first node whose name matches an element type+index pattern.
 */
function resolveElementMesh(object) {
  let current = object;
  while (current) {
    if (ELEMENT_NAME_RE.test(current.name)) return current;
    current = current.parent;
  }
  return null;
}

// LEFT stays unbound so element click-pick on the <primitive> keeps working.
const NavControls = () => {
  const ref = useRef(null);
  useEffect(() => {
    const onShift = (e) => {
      if (e.key !== 'Shift' || !ref.current) return;
      ref.current.mouseButtons.MIDDLE = e.type === 'keydown'
        ? THREE.MOUSE.ROTATE
        : THREE.MOUSE.PAN;
    };
    window.addEventListener('keydown', onShift);
    window.addEventListener('keyup',   onShift);
    return () => {
      window.removeEventListener('keydown', onShift);
      window.removeEventListener('keyup',   onShift);
    };
  }, []);
  return (
    <OrbitControls
      ref={ref}
      makeDefault
      enableDamping
      mouseButtons={{
        LEFT:   undefined,
        MIDDLE: THREE.MOUSE.PAN,
        RIGHT:  THREE.MOUSE.ROTATE,
      }}
    />
  );
};

const SelectableModel = ({ url, onElementSelect, selectedMesh, focusElementName, focusNonce, frameModelRef, modelOpacity = 1 }) => {
  const { scene } = useGLTF(url);
  const { camera, controls } = useThree();
  const prevRef = useRef(null);

  useEffect(() => {
    // Wait for `controls` so the initial auto-frame fires once with the target
    // already wired up — otherwise the effect re-runs when controls mount.
    if (!scene || !controls) return;
    const frame = ({ iso = false } = {}) => {
      const box = new THREE.Box3().setFromObject(scene);
      if (box.isEmpty()) return;

      const center = box.getCenter(new THREE.Vector3());
      const size = box.getSize(new THREE.Vector3());
      const maxDim = Math.max(size.x, size.y, size.z);
      const fov = camera.fov * (Math.PI / 180);
      const distance = (maxDim / (2 * Math.tan(fov / 2))) * 1.5;

      // Iso: equal X/Y/Z offsets so the projection lines are 45° (true iso
      // under an ortho camera, near-iso under perspective — matches Revit's
      // Default 3D View). Default uses a slightly elevated 3/4 angle.
      const [dx, dy, dz] = iso
        ? [distance / Math.sqrt(3), distance / Math.sqrt(3), distance / Math.sqrt(3)]
        : [distance * 0.5, distance * 0.6, distance * 0.7];

      camera.position.set(center.x + dx, center.y + dy, center.z + dz);
      camera.lookAt(center);
      camera.updateProjectionMatrix();
      if (controls?.target) {
        controls.target.copy(center);
        controls.update?.();
      }
    };
    frameModelRef.current = frame;
    frame();
    return () => { if (frameModelRef.current === frame) frameModelRef.current = null; };
  }, [scene, camera, controls]);

  const applyHighlight = (mesh) => {
    if (!mesh?.material) return;
    // GLTFLoader dedupes identical materials, so every grey column may
    // share one material reference — mutating it in place would bleed
    // the highlight across all of them. Clone the material the first
    // time we touch this mesh so subsequent edits are local.
    if (!mesh.userData._materialCloned) {
      mesh.material = mesh.material.clone();
      mesh.userData._materialCloned = true;
    }
    const mat = mesh.material;
    mesh.userData._origColor    = mat.color?.clone?.() ?? null;
    mesh.userData._origEmissive = mat.emissive?.clone?.() ?? null;
    mesh.userData._origEI       = mat.emissiveIntensity ?? 0;
    if (mat.emissive !== undefined) {
      mat.emissive.set(0x3399ff);
      mat.emissiveIntensity = 0.7;
    } else if (mat.color) {
      mat.color.set(0x88bbff);
    }
    mat.needsUpdate = true;
  };

  const clearHighlight = (mesh) => {
    if (!mesh?.material) return;
    const mat = mesh.material;
    if (mesh.userData._origEmissive !== null && mat.emissive !== undefined) {
      mat.emissive.copy(mesh.userData._origEmissive);
      mat.emissiveIntensity = mesh.userData._origEI;
    } else if (mesh.userData._origColor !== null && mat.color) {
      mat.color.copy(mesh.userData._origColor);
    }
    mat.needsUpdate = true;
  };

  const selectMesh = (target) => {
    if (prevRef.current && prevRef.current !== target) {
      clearHighlight(prevRef.current);
    }
    applyHighlight(target);
    prevRef.current = target;
  };

  const handleClick = useCallback((e) => {
    e.stopPropagation();
    const target = resolveElementMesh(e.object);
    if (!target) return;
    const match = ELEMENT_NAME_RE.exec(target.name);
    if (!match) return;

    selectMesh(target);
    onElementSelect(match[1], parseInt(match[2], 10));
  }, [onElementSelect]);

  // Clear highlight when EditPanel is closed (selectedMesh set to null)
  useEffect(() => {
    if (!selectedMesh && prevRef.current) {
      clearHighlight(prevRef.current);
      prevRef.current = null;
    }
  }, [selectedMesh]);

  // Centre the camera on a mesh by name AND apply the same blue-glow
  // highlight a direct mesh click would. Used by the review-queue list so
  // the reviewer can see where the flagged column is, not just have the
  // camera land near it. Depends on `focusNonce` so a repeat click on the
  // same column re-fires the effect; `focusElementName` alone wouldn't,
  // since the value is unchanged.
  useEffect(() => {
    if (!focusElementName || !scene) return;
    const target = scene.getObjectByName(focusElementName);
    if (!target) return;

    selectMesh(target);

    const center = new THREE.Box3().setFromObject(target).getCenter(new THREE.Vector3());
    if (controls?.target) {
      // Keep the camera's offset from the prior target so the user's
      // current viewing angle is preserved; just slide the focus point.
      const offset = camera.position.clone().sub(controls.target);
      controls.target.copy(center);
      camera.position.copy(center).add(offset);
      controls.update?.();
    } else {
      camera.lookAt(center);
    }
  }, [focusNonce, focusElementName, scene, camera, controls]);

  // Live model transparency: the toolbar slider sets it and it applies to every
  // glb material, so you can see through the model to the floor plan / interior.
  // depthWrite off while translucent so overlapping parts show through too.
  useEffect(() => {
    if (!scene) return;
    scene.traverse((o) => {
      if (!o.isMesh || !o.material) return;
      const mats = Array.isArray(o.material) ? o.material : [o.material];
      mats.forEach((m) => {
        m.transparent = modelOpacity < 1;
        m.opacity = modelOpacity;
        m.depthWrite = modelOpacity >= 1;
        m.needsUpdate = true;
      });
    });
  }, [scene, modelOpacity]);

  return <primitive object={scene} onClick={handleClick} />;
};

// Floor-plan ground plane: the source drawing laid flat under the model. The
// backend placed every vertex with the same px->world transform the walls use, and
// UV = normalized pixel, so the plan aligns with the model at every grid line.
// rotation-x=-90° matches the exporter's Z-up->Y-up so it lies on the ground; a
// small drop keeps it just under the grid lines to avoid z-fighting. Lives inside
// <Stage> so Stage's auto-fit transforms it together with the model.
function FloorPlanMesh({ floorPlan, imageUrl }) {
  const texture = useTexture(imageUrl);
  const geometry = useMemo(() => {
    const g = new THREE.BufferGeometry();
    g.setAttribute('position', new THREE.BufferAttribute(new Float32Array(floorPlan.vertices.flat()), 3));
    g.setAttribute('uv', new THREE.BufferAttribute(new Float32Array(floorPlan.uvs.flat()), 2));
    g.setIndex(floorPlan.indices);
    g.computeVertexNormals();
    return g;
  }, [floorPlan]);

  useEffect(() => () => geometry.dispose(), [geometry]);
  useEffect(() => {
    // glTF/normalized-UV convention: DON'T flip, so uv=(px/W,py/H) samples image
    // pixel (px,py) — the texel lands exactly where geometry from that pixel sits.
    texture.flipY = false;
    texture.colorSpace = THREE.SRGBColorSpace;
    texture.needsUpdate = true;
  }, [texture]);

  return (
    <mesh geometry={geometry} rotation-x={-Math.PI / 2} position={[0, -5, 0]} renderOrder={-1}>
      <meshBasicMaterial map={texture} side={THREE.DoubleSide} toneMapped={false} />
    </mesh>
  );
}

const Viewer = ({ modelUrl, onElementSelect, selectedMesh, focusElementName, focusNonce, floorPlan, floorPlanImageUrl }) => {
  const frameModelRef = useRef(null);
  const [showFloorPlan, setShowFloorPlan] = useState(true);
  const [modelOpacity, setModelOpacity] = useState(1);
  const hasFloorPlan = !!(floorPlan && floorPlanImageUrl);
  const lastMmbTs = useRef(0);

  const handlePointerDown = (e) => {
    if (e.button !== 1) return;
    const now = performance.now();
    if (now - lastMmbTs.current < 300) frameModelRef.current?.();
    lastMmbTs.current = now;
  };

  useEffect(() => {
    const onKey = (e) => {
      if (e.key.toLowerCase() !== 'f') return;
      // Don't steal Ctrl+F / Cmd+F (browser find) or Alt+F (browser menus).
      if (e.ctrlKey || e.metaKey || e.altKey) return;
      // Don't fire while the user is typing into an EditPanel field.
      const tag = (e.target?.tagName || '').toLowerCase();
      if (tag === 'input' || tag === 'textarea' || e.target?.isContentEditable) return;
      frameModelRef.current?.();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, []);

  if (!modelUrl) {
    return (
      <div className="w-full h-full bg-slate-900 flex items-center justify-center">
        <div className="text-center space-y-3 text-slate-500">
          <span className="text-6xl block">🏗️</span>
          <p className="text-xl font-light">No Model Loaded</p>
          <p className="text-sm opacity-60">Upload a floor plan to generate your 3D BIM model</p>
        </div>
      </div>
    );
  }

  return (
    <div className="relative w-full h-full bg-slate-900">
      <div className="absolute top-3 left-3 z-10 flex gap-2">
        <button
          onClick={() => frameModelRef.current?.()}
          className="bg-slate-800/70 hover:bg-slate-700 text-slate-200 text-xs px-3 py-1.5 rounded-md backdrop-blur transition"
          title="Reset view (F)"
        >
          ⌂ Reset view
        </button>
        <button
          onClick={() => frameModelRef.current?.({ iso: true })}
          className="bg-slate-800/70 hover:bg-slate-700 text-slate-200 text-xs px-3 py-1.5 rounded-md backdrop-blur transition"
          title="Snap to isometric view"
        >
          🏠 Home
        </button>
        {hasFloorPlan && (
          <label
            className="bg-slate-800/70 hover:bg-slate-700 text-slate-200 text-xs px-3 py-1.5 rounded-md backdrop-blur transition flex items-center gap-2 cursor-pointer"
            title="Show the source floor plan under the model"
          >
            <input
              type="checkbox"
              checked={showFloorPlan}
              onChange={(e) => setShowFloorPlan(e.target.checked)}
              className="w-3.5 h-3.5 accent-indigo-500"
            />
            🗺️ Floor plan
          </label>
        )}
        <div
          className="bg-slate-800/70 text-slate-200 text-xs px-3 py-1.5 rounded-md backdrop-blur flex items-center gap-2"
          title="Model opacity — drag to see through the model to the floor plan / interior"
        >
          🫥 Opacity
          <input
            type="range"
            min="10"
            max="100"
            step="5"
            value={Math.round(modelOpacity * 100)}
            onChange={(e) => setModelOpacity(Number(e.target.value) / 100)}
            className="w-24 accent-indigo-500 cursor-pointer"
          />
          <span className="tabular-nums w-9 text-right">{Math.round(modelOpacity * 100)}%</span>
        </div>
      </div>
      <ViewerErrorBoundary>
        <Canvas
          shadows
          dpr={[1, 2]}
          camera={{ fov: 50, position: [10, 10, 10] }}
          onPointerDown={handlePointerDown}
        >
          <Suspense fallback={null}>
            <Stage environment="city" intensity={0.6}>
              <SelectableModel
                url={modelUrl}
                onElementSelect={onElementSelect}
                selectedMesh={selectedMesh}
                focusElementName={focusElementName}
                focusNonce={focusNonce}
                frameModelRef={frameModelRef}
                modelOpacity={modelOpacity}
              />
              {hasFloorPlan && showFloorPlan && (
                <FloorPlanMesh floorPlan={floorPlan} imageUrl={floorPlanImageUrl} />
              )}
            </Stage>
          </Suspense>
          <NavControls />
          <GizmoHelper alignment="top-right" margin={[80, 80]}>
            <GizmoViewcube />
          </GizmoHelper>
          {/* renderPriority={2} so this helper skips the main-scene re-render
              that renderPriority=1 (ViewCube) already pays for each frame. */}
          <GizmoHelper alignment="top-right" margin={[80, 190]} renderPriority={2}>
            <GizmoViewport axisColors={['#ff5252', '#7cb342', '#42a5f5']} labelColor="white" />
          </GizmoHelper>
          <Environment preset="city" />
        </Canvas>
      </ViewerErrorBoundary>
    </div>
  );
};

export default Viewer;
