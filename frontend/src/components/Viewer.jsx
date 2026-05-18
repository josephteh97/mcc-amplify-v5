import React, { Suspense, useRef, useCallback, useEffect } from 'react';
import { Canvas, useThree } from '@react-three/fiber';
import { OrbitControls, Stage, useGLTF, Environment } from '@react-three/drei';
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

const SelectableModel = ({ url, onElementSelect, selectedMesh, focusElementName, focusNonce }) => {
  const { scene } = useGLTF(url);
  const { camera, controls } = useThree();
  const prevRef = useRef(null);

  // Zoom-to-fit: frame the entire model after it loads
  useEffect(() => {
    if (!scene) return;
    const box = new THREE.Box3().setFromObject(scene);
    if (box.isEmpty()) return;

    const center = box.getCenter(new THREE.Vector3());
    const size = box.getSize(new THREE.Vector3());
    const maxDim = Math.max(size.x, size.y, size.z);
    const fov = camera.fov * (Math.PI / 180);
    // Distance to fit object in view, with 1.5x padding
    const distance = (maxDim / (2 * Math.tan(fov / 2))) * 1.5;

    camera.position.set(
      center.x + distance * 0.5,
      center.y + distance * 0.6,
      center.z + distance * 0.7
    );
    camera.lookAt(center);
    camera.updateProjectionMatrix();
  }, [scene, camera]);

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
      mat.emissive.set(0xffaa00);
      mat.emissiveIntensity = 0.7;
    } else if (mat.color) {
      mat.color.set(0xffdd55);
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

  // Centre the camera on a mesh by name AND apply the same orange-glow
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

  return <primitive object={scene} onClick={handleClick} />;
};

const Viewer = ({ modelUrl, onElementSelect, selectedMesh, focusElementName, focusNonce }) => {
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
    <div className="w-full h-full bg-slate-900">
      <ViewerErrorBoundary>
        <Canvas shadows dpr={[1, 2]} camera={{ fov: 50, position: [10, 10, 10] }}>
          <Suspense fallback={null}>
            <Stage environment="city" intensity={0.6}>
              <SelectableModel
                url={modelUrl}
                onElementSelect={onElementSelect}
                selectedMesh={selectedMesh}
                focusElementName={focusElementName}
                focusNonce={focusNonce}
              />
            </Stage>
          </Suspense>
          <OrbitControls makeDefault />
          <Environment preset="city" />
        </Canvas>
      </ViewerErrorBoundary>
    </div>
  );
};

export default Viewer;
